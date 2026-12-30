import json
from datetime import datetime, timezone

import pytest
from click.testing import CliRunner
from gptme_voice.realtime.call import main as call_main
from gptme_voice.realtime.twilio_integration import (
    OutboundCallSettings,
    build_connect_stream_twiml,
    build_stream_url,
    create_outbound_call,
    outbound_identity_params,
    resolve_outbound_call_settings,
    sign_stream_params,
    verify_stream_params,
)


def test_build_stream_url_normalizes_https_base_url():
    assert build_stream_url("https://voice.example") == "wss://voice.example/twilio"


def test_build_stream_url_accepts_bare_host_with_path():
    assert (
        build_stream_url("voice.example/realtime")
        == "wss://voice.example/realtime/twilio"
    )


def test_build_connect_stream_twiml_embeds_stream_url():
    twiml = build_connect_stream_twiml("wss://voice.example/twilio")

    assert 'url="wss://voice.example/twilio"' in twiml
    assert twiml.startswith('<?xml version="1.0" encoding="UTF-8"?>')


def test_build_connect_stream_twiml_with_custom_params():
    twiml = build_connect_stream_twiml(
        "wss://voice.example/twilio",
        custom_params={"from_number": "+46700000001", "name": "Erik"},
    )

    assert 'name="from_number" value="+46700000001"' in twiml
    assert 'name="name" value="Erik"' in twiml
    assert "<Parameter" in twiml


def test_build_connect_stream_twiml_escapes_url():
    twiml = build_connect_stream_twiml(
        'wss://voice.example/twilio?token="abc"&mode=fast'
    )

    assert "&quot;abc&quot;" in twiml
    assert "&amp;mode=fast" in twiml


def test_resolve_outbound_call_settings_uses_config_fallbacks(monkeypatch):
    values = {
        "TWILIO_ACCOUNT_SID": "AC123",
        "TWILIO_AUTH_TOKEN": "secret",
        "TWILIO_PHONE_NUMBER": "+15551234567",
        "TWILIO_PUBLIC_BASE_URL": "https://voice.example",
    }
    monkeypatch.setattr(
        "gptme_voice.realtime.twilio_integration._get_config_env",
        lambda name: values.get(name),
    )

    settings = resolve_outbound_call_settings()

    assert settings == OutboundCallSettings(
        account_sid="AC123",
        auth_token="secret",
        from_number="+15551234567",
        stream_url="wss://voice.example/twilio",
    )


@pytest.fixture(autouse=True)
def _no_voice_server(monkeypatch):
    """Placing a call also asks the voice server to prepare it."""
    monkeypatch.setattr(
        "gptme_voice.realtime.twilio_integration._request_preparation",
        lambda *args: None,
    )


def test_create_outbound_call_uses_twilio_client(monkeypatch):
    monkeypatch.setattr(
        "gptme_voice.realtime.twilio_integration.time.time", lambda: 1_800_000_000
    )
    captured = {}

    class FakeCalls:
        def create(self, **kwargs):
            captured.update(kwargs)

            class Response:
                sid = "CA123"

            return Response()

    class FakeClient:
        def __init__(self, account_sid, auth_token):
            captured["account_sid"] = account_sid
            captured["auth_token"] = auth_token
            self.calls = FakeCalls()

    settings = OutboundCallSettings(
        account_sid="AC123",
        auth_token="secret",
        from_number="+15551234567",
        stream_url="wss://voice.example/twilio",
    )

    sid = create_outbound_call("+46701234567", settings, client_cls=FakeClient)

    assert sid == "CA123"
    assert captured == {
        "account_sid": "AC123",
        "auth_token": "secret",
        "to": "+46701234567",
        "from_": "+15551234567",
        "twiml": build_connect_stream_twiml(
            "wss://voice.example/twilio",
            sign_stream_params(outbound_identity_params("+46701234567"), "secret"),
        ),
        "status_callback": "https://voice.example/outbound/status",
    }
    assert 'name="stream_token"' in captured["twiml"]


def test_stream_token_authenticates_every_parameter():
    params = sign_stream_params(
        {"from_number": "+46701234567", "direction": "outbound"}, "secret", now=1000
    )
    assert verify_stream_params(params, "secret", now=1000)
    # Wrong key, tampered or extra parameters, and a missing token all fail.
    assert not verify_stream_params(params, "other", now=1000)
    assert not verify_stream_params(
        {**params, "from_number": "+15550000000"}, "secret", now=1000
    )
    assert not verify_stream_params({**params, "handoff_id": "x"}, "secret", now=1000)
    assert not verify_stream_params(
        {k: v for k, v in params.items() if k != "stream_token"}, "secret", now=1000
    )
    assert not verify_stream_params(
        {**params, "stream_token": "v1.1000.deadbeef"}, "secret", now=1000
    )


def test_stream_token_expires_unless_ttl_disabled():
    params = sign_stream_params({"from_number": "+46701234567"}, "secret", now=1000)
    assert verify_stream_params(params, "secret", now=1000 + 599)
    assert not verify_stream_params(params, "secret", now=1000 + 601)
    assert not verify_stream_params(params, "secret", now=1000 - 120)
    assert verify_stream_params(params, "secret", now=1000 + 7200, ttl_seconds=None)


def test_create_outbound_call_writes_missed_call_context(tmp_path):
    class FakeCalls:
        def create(self, **kwargs):
            class Response:
                sid = "CA" + "c" * 32

            return Response()

    class FakeClient:
        def __init__(self, account_sid, auth_token):
            self.calls = FakeCalls()

    settings = OutboundCallSettings(
        account_sid="AC123",
        auth_token="secret",
        from_number="+15551234567",
        stream_url="wss://voice.example/twilio",
    )
    generated_at = datetime.now(timezone.utc).isoformat()
    sid = create_outbound_call(
        "+46701234567",
        settings,
        client_cls=FakeClient,
        workspace=str(tmp_path),
        missed_call_context={"text": "standup brief", "generated_at": generated_at},
        call_type="standup",
        context_file="state/standup-brief.json",
    )

    note_path = tmp_path / "state" / "voice-calls" / "missed-call-context.json"
    note = json.loads(note_path.read_text())
    assert sid == "CA" + "c" * 32
    assert note["type"] == "standup"
    assert note["sid"] == sid
    assert note["caller"] == "+46701234567"
    assert note["context_file"] == "state/standup-brief.json"
    assert note["context"]["text"] == "standup brief"


@pytest.mark.parametrize("workspace_form", ["plain", "parent", "symlink"])
def test_create_outbound_call_writes_note_from_context_file_only(
    tmp_path, workspace_form
):
    workspace = tmp_path
    if workspace_form == "parent":
        child = tmp_path / "child"
        child.mkdir()
        workspace = child / ".."
    elif workspace_form == "symlink":
        workspace = tmp_path / "alias"
        workspace.symlink_to(tmp_path, target_is_directory=True)

    class FakeCalls:
        def create(self, **kwargs):
            class Response:
                sid = "CA" + "c" * 32

            return Response()

    class FakeClient:
        def __init__(self, account_sid, auth_token):
            self.calls = FakeCalls()

    settings = OutboundCallSettings(
        account_sid="AC123",
        auth_token="secret",
        from_number="+15551234567",
        stream_url="wss://voice.example/twilio",
    )
    sid = create_outbound_call(
        "+46701234567",
        settings,
        client_cls=FakeClient,
        workspace=str(workspace),
        call_type="general",
        context_file="state/prepared-context.json",
    )

    note_path = tmp_path / "state" / "voice-calls" / "missed-call-context.json"
    note = json.loads(note_path.read_text())
    assert sid == "CA" + "c" * 32
    assert note["type"] == "general"
    assert note["sid"] == sid
    assert note["caller"] == "+46701234567"
    assert note["context_file"] == "state/prepared-context.json"
    assert "context" not in note


@pytest.mark.parametrize(
    "context_file", ["../outside.json", "/etc/passwd", "escape/note.json"]
)
def test_create_outbound_call_rejects_outside_context_file_before_dialling(
    tmp_path, context_file
):
    (tmp_path / "escape").symlink_to(tmp_path.parent, target_is_directory=True)
    placed = []

    class FakeCalls:
        def create(self, **kwargs):
            placed.append(kwargs)

            class Response:
                sid = "CA" + "c" * 32

            return Response()

    class FakeClient:
        def __init__(self, account_sid, auth_token):
            self.calls = FakeCalls()

    settings = OutboundCallSettings(
        account_sid="AC123",
        auth_token="secret",
        from_number="+15551234567",
        stream_url="wss://voice.example/twilio",
    )
    with pytest.raises(ValueError, match="outside workspace"):
        create_outbound_call(
            "+46701234567",
            settings,
            client_cls=FakeClient,
            workspace=str(tmp_path),
            context_file=context_file,
        )

    assert placed == []
    note_path = tmp_path / "state" / "voice-calls" / "missed-call-context.json"
    assert not note_path.exists()


@pytest.mark.parametrize("workspace", [None, ""])
def test_create_outbound_call_requires_workspace_for_context_file(workspace):
    def unexpected_client(*args):
        pytest.fail("Twilio client must not be constructed for invalid context")

    settings = OutboundCallSettings(
        account_sid="AC123",
        auth_token="secret",
        from_number="+15551234567",
        stream_url="wss://voice.example/twilio",
    )
    with pytest.raises(ValueError, match="workspace is required"):
        create_outbound_call(
            "+46701234567",
            settings,
            client_cls=unexpected_client,
            workspace=workspace,
            context_file="state/prepared-context.json",
        )


@pytest.mark.parametrize("explicit_workspace", [True, False])
@pytest.mark.parametrize("context_file", ["../outside.json", "/etc/passwd", ""])
def test_call_cli_rejects_outside_context_file(
    monkeypatch, tmp_path, explicit_workspace, context_file
):
    monkeypatch.chdir(tmp_path)
    constructed = []

    class FakeClient:
        def __init__(self, *args):
            constructed.append(args)
            pytest.fail("Twilio client must not be constructed for invalid context")

    monkeypatch.setattr("twilio.rest.Client", FakeClient)
    monkeypatch.setattr(
        "gptme_voice.realtime.call.resolve_outbound_call_settings",
        lambda **_: OutboundCallSettings(
            account_sid="AC123",
            auth_token="secret",
            from_number="+15551234567",
            stream_url="wss://voice.example/twilio",
        ),
    )

    args = ["+46701234567", "--context-file", context_file]
    if explicit_workspace:
        args.extend(["--workspace", str(tmp_path)])
    result = CliRunner().invoke(call_main, args)

    assert result.exit_code == 1, result.output
    assert "outside workspace" in result.output
    assert constructed == []


@pytest.mark.parametrize("explicit_workspace", [True, False])
def test_call_cli_passes_context_file_to_outbound_call(
    monkeypatch, tmp_path, explicit_workspace
):
    monkeypatch.chdir(tmp_path)
    captured = {}

    monkeypatch.setattr(
        "gptme_voice.realtime.call.resolve_outbound_call_settings",
        lambda **_: OutboundCallSettings(
            account_sid="AC123",
            auth_token="secret",
            from_number="+15551234567",
            stream_url="wss://voice.example/twilio",
        ),
    )

    def fake_create(to_number, settings, **kwargs):
        captured["to_number"] = to_number
        captured.update(kwargs)
        return "CA" + "c" * 32

    monkeypatch.setattr("gptme_voice.realtime.call.create_outbound_call", fake_create)

    args = [
        "+46701234567",
        "--context-file",
        "state/prepared-context.json",
        "--call-type",
        "general",
    ]
    if explicit_workspace:
        args.extend(["--workspace", str(tmp_path)])
    result = CliRunner().invoke(call_main, args)

    assert result.exit_code == 0, result.output
    assert captured["to_number"] == "+46701234567"
    assert captured["workspace"] == str(tmp_path)
    assert captured["context_file"] == "state/prepared-context.json"
    assert captured["call_type"] == "general"


def test_outbound_identity_params_preserve_dialed_remote_party():
    params = outbound_identity_params("+46701234567", {"handoff_id": "abc"})

    assert params == {
        "handoff_id": "abc",
        "from_number": "+46701234567",
        "remote_party": "+46701234567",
        "direction": "outbound",
    }


def test_call_cli_dry_run_prints_twiml(monkeypatch):
    monkeypatch.setattr(
        "gptme_voice.realtime.call.resolve_outbound_call_settings",
        lambda **_: OutboundCallSettings(
            account_sid="AC123",
            auth_token="secret",
            from_number="+15551234567",
            stream_url="wss://voice.example/twilio",
        ),
    )

    result = CliRunner().invoke(
        call_main,
        ["+46701234567", "--dry-run"],
    )

    assert result.exit_code == 0
    assert 'url="wss://voice.example/twilio"' in result.output
    assert 'name="from_number" value="+46701234567"' in result.output
    assert 'name="remote_party" value="+46701234567"' in result.output
