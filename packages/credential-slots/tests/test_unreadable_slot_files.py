"""A slot or fingerprint file that cannot be decoded reads as unreadable (gptme-contrib#3558)."""

from __future__ import annotations

from pathlib import Path

import pytest
from credential_slots import SlotManager
from credential_slots.manager import _read_refresh_token, read_slot_expiry

# A slot truncated mid-way through a multibyte character, and a document deep
# enough to overflow the JSON decoder's recursion limit.
_CORRUPT = {
    "truncated-utf8": b'{"claudeAiOauth": {"expiresAt": 1, "x": "\xe2\x82"}}',
    "deeply-nested": b"[" * 100_000,
}


@pytest.fixture(params=sorted(_CORRUPT))
def corrupt(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    path = tmp_path / "slot.json"
    path.write_bytes(_CORRUPT[request.param])
    return path


def test_read_slot_expiry_returns_none(corrupt: Path) -> None:
    assert read_slot_expiry(corrupt) is None


def test_read_refresh_token_returns_none(corrupt: Path) -> None:
    assert _read_refresh_token(corrupt) is None


def test_read_stored_fingerprint_returns_none(
    corrupt: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    creds = tmp_path / "creds"
    creds.mkdir()
    mgr = SlotManager(creds_dir=creds, subscriptions=["bob"])
    mgr.fingerprint_path("bob").write_bytes(corrupt.read_bytes())
    assert mgr.read_stored_fingerprint("bob") is None


def test_slot_is_fresh_refuses_instead_of_raising(
    corrupt: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    creds = tmp_path / "creds"
    creds.mkdir()
    mgr = SlotManager(creds_dir=creds, subscriptions=["bob"])
    mgr.slot_path("bob").write_bytes(corrupt.read_bytes())
    fresh, reason = mgr.slot_is_fresh("bob")
    assert fresh is False
    assert "unreadable" in reason.lower()
    assert mgr.slot_has_refresh_token("bob") is False
