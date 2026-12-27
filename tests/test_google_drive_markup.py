"""Regression tests ensuring scripts/google_drive.py does not parse untrusted text as Rich markup."""

from __future__ import annotations

import importlib.util
import sys
import types
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner
from rich.console import Console

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "google_drive.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("google_drive", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def gd_mod(monkeypatch):
    mod = _load_module()
    buf = StringIO()
    test_console = Console(file=buf, force_terminal=False, width=200)
    monkeypatch.setattr(mod, "console", test_console)
    return mod, buf


def _make_drive_service(files=None, file_info=None, error=None):
    service = MagicMock()
    if error is not None:
        service.files.return_value.list.return_value.execute.side_effect = error
        service.files.return_value.get.return_value.execute.side_effect = error
    else:
        service.files.return_value.list.return_value.execute.return_value = {
            "files": files or []
        }
        service.files.return_value.get.return_value.execute.return_value = (
            file_info or {}
        )
    return service


def _make_docs_service(title="", text="", error=None):
    service = MagicMock()
    if error is not None:
        service.documents.return_value.get.return_value.execute.side_effect = error
    else:
        service.documents.return_value.get.return_value.execute.return_value = {
            "title": title,
            "body": {
                "content": [
                    {"paragraph": {"elements": [{"textRun": {"content": text}}]}}
                ]
            },
        }
    return service


@pytest.mark.parametrize("fmt", ["text", "markdown"])
def test_read_preserves_brackets_and_emoji_in_title_and_body(gd_mod, monkeypatch, fmt):
    mod, buf = gd_mod
    title = "Doc [bold] [/title] :smile:"
    body = "Line with [/usr] and [red]tag[/red] and :smile:\n"
    monkeypatch.setattr(
        mod,
        "get_google_service",
        lambda *a, **kw: _make_docs_service(title=title, text=body),
    )

    result = CliRunner().invoke(mod.cli, ["read", "doc-1", "--format", fmt])
    assert result.exit_code == 0, result.output
    out = buf.getvalue()
    assert title in out
    assert "[/usr]" in out
    assert "[red]tag[/red]" in out
    assert ":smile:" in out


def test_search_no_results_preserves_query_brackets(gd_mod, monkeypatch):
    mod, buf = gd_mod
    monkeypatch.setattr(
        mod, "get_google_service", lambda *a, **kw: _make_drive_service(files=[])
    )

    result = CliRunner().invoke(mod.cli, ["search", "q[/bad][bold]"])
    assert result.exit_code == 0, result.output
    assert "q[/bad][bold]" in buf.getvalue()


def test_search_results_preserve_query_and_filename_brackets(gd_mod, monkeypatch):
    mod, buf = gd_mod
    files = [
        {
            "id": "file-123456789012345",
            "name": "Report [Q4] [/draft]",
            "modifiedTime": "2026-12-27T00:00:00Z",
            "webViewLink": "https://docs.google.com/document/d/[id]/edit",
        }
    ]
    monkeypatch.setattr(
        mod, "get_google_service", lambda *a, **kw: _make_drive_service(files=files)
    )

    result = CliRunner().invoke(mod.cli, ["search", "Report [/q]"])
    assert result.exit_code == 0, result.output
    out = buf.getvalue()
    assert "Report [/q]" in out
    assert "Report [Q4] [/draft]" in out


def test_recent_preserves_name_and_owner_brackets(gd_mod, monkeypatch):
    mod, buf = gd_mod
    files = [
        {
            "id": "doc-1",
            "name": "Notes [bold] [/x]",
            "modifiedTime": "2026-12-27T00:00:00Z",
            "owners": [{"displayName": "Alice [/a]"}],
        }
    ]
    monkeypatch.setattr(
        mod, "get_google_service", lambda *a, **kw: _make_drive_service(files=files)
    )

    result = CliRunner().invoke(mod.cli, ["recent"])
    assert result.exit_code == 0, result.output
    out = buf.getvalue()
    assert "Notes [bold] [/x]" in out
    assert "Alice [/a]" in out


def test_list_folder_preserves_filename_brackets(gd_mod, monkeypatch):
    mod, buf = gd_mod
    files = [
        {
            "id": "item-1",
            "name": "Folder [v1] [/dir]",
            "mimeType": "application/vnd.google-apps.folder",
            "modifiedTime": "2026-12-27T00:00:00Z",
        }
    ]
    monkeypatch.setattr(
        mod, "get_google_service", lambda *a, **kw: _make_drive_service(files=files)
    )

    result = CliRunner().invoke(mod.cli, ["list-folder", "folder-1"])
    assert result.exit_code == 0, result.output
    assert "Folder [v1] [/dir]" in buf.getvalue()


def test_info_preserves_metadata_brackets_and_emoji(gd_mod, monkeypatch):
    mod, buf = gd_mod
    file_info = {
        "id": "doc-[1]",
        "name": "Spec [bold] [/name]",
        "mimeType": "application/vnd.google-apps.document",
        "createdTime": "2026-12-01T00:00:00Z",
        "modifiedTime": "2026-12-27T00:00:00Z",
        "webViewLink": "https://example.com/[id]",
        "owners": [{"displayName": "Bob [/owner]"}],
        "description": "Contains [/desc] and [red]text[/red] :smile:",
    }
    monkeypatch.setattr(
        mod,
        "get_google_service",
        lambda *a, **kw: _make_drive_service(file_info=file_info),
    )

    result = CliRunner().invoke(mod.cli, ["info", "doc-1"])
    assert result.exit_code == 0, result.output
    out = buf.getvalue()
    assert "Spec [bold] [/name]" in out
    assert "Bob [/owner]" in out
    assert "Contains [/desc] and [red]text[/red] :smile:" in out


@pytest.mark.parametrize(
    "args",
    [
        ["search", "q"],
        ["read", "doc-1"],
        ["recent"],
        ["list-folder", "folder-1"],
        ["info", "doc-1"],
    ],
)
def test_error_handlers_preserve_brackets_in_exceptions(gd_mod, monkeypatch, args):
    mod, buf = gd_mod
    err = RuntimeError("API failure at [/err] [bold]")
    monkeypatch.setattr(mod, "get_google_service", MagicMock(side_effect=err))

    result = CliRunner().invoke(mod.cli, args)
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "API failure at [/err] [bold]" in buf.getvalue()


def _stub_google_imports(monkeypatch, *, creds_obj=None, build_fn=None):
    google_mod = types.ModuleType("google")
    auth_mod = types.ModuleType("google.auth")
    transport_mod = types.ModuleType("google.auth.transport")
    requests_mod = types.ModuleType("google.auth.transport.requests")
    setattr(requests_mod, "Request", MagicMock())

    oauth2_mod = types.ModuleType("google.oauth2")
    credentials_mod = types.ModuleType("google.oauth2.credentials")
    setattr(credentials_mod, "Credentials", MagicMock())

    oauthlib_mod = types.ModuleType("google_auth_oauthlib")
    flow_mod = types.ModuleType("google_auth_oauthlib.flow")
    flow_cls = MagicMock()
    flow_cls.from_client_secrets_file.return_value.run_local_server.return_value = (
        creds_obj
    )
    setattr(flow_mod, "InstalledAppFlow", flow_cls)

    apiclient_mod = types.ModuleType("googleapiclient")
    discovery_mod = types.ModuleType("googleapiclient.discovery")
    setattr(discovery_mod, "build", build_fn or MagicMock())

    for name, module in {
        "google": google_mod,
        "google.auth": auth_mod,
        "google.auth.transport": transport_mod,
        "google.auth.transport.requests": requests_mod,
        "google.oauth2": oauth2_mod,
        "google.oauth2.credentials": credentials_mod,
        "google_auth_oauthlib": oauthlib_mod,
        "google_auth_oauthlib.flow": flow_mod,
        "googleapiclient": apiclient_mod,
        "googleapiclient.discovery": discovery_mod,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)


def test_get_google_service_missing_creds_preserves_brackets(
    gd_mod, monkeypatch, tmp_path
):
    mod, buf = gd_mod
    _stub_google_imports(monkeypatch)
    creds_path = tmp_path / "dir[/bad][bold]" / "creds.json"
    token_path = tmp_path / "token.json"
    monkeypatch.setenv("GOOGLE_CREDENTIALS_PATH", str(creds_path))
    monkeypatch.setenv("GOOGLE_TOKEN_PATH", str(token_path))

    with pytest.raises(SystemExit) as exc_info:
        mod.get_google_service()

    assert exc_info.value.code == 1
    assert str(creds_path) in buf.getvalue()


def test_get_google_service_saved_token_preserves_brackets(
    gd_mod, monkeypatch, tmp_path
):
    mod, buf = gd_mod
    creds_path = tmp_path / "creds.json"
    creds_path.write_text("{}", encoding="utf-8")
    token_path = tmp_path / "tok[/bad][bold]" / "token.json"
    monkeypatch.setenv("GOOGLE_CREDENTIALS_PATH", str(creds_path))
    monkeypatch.setenv("GOOGLE_TOKEN_PATH", str(token_path))

    fake_creds = MagicMock()
    fake_creds.to_json.return_value = '{"token": "ok"}'
    fake_service = object()
    build_fn = MagicMock(return_value=fake_service)
    _stub_google_imports(monkeypatch, creds_obj=fake_creds, build_fn=build_fn)

    service = mod.get_google_service()

    assert service is fake_service
    assert token_path.exists()
    assert str(token_path) in buf.getvalue()
