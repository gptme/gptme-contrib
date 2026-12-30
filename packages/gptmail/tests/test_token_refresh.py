"""Tests for cross-process OAuth2 token refresh serialization.

The key invariant: when two callers race to refresh a rotating single-use
refresh token, exactly one network call is made.  The second caller must
reuse the persisted state written by the first.
"""

import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest


from gptmail.communication_utils.auth.refresh import (
    refresh_twitter_token_if_needed,
    token_refresh_lock,
)
from gptmail.communication_utils.auth.tokens import TokenInfo


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_EXPIRED = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
_FUTURE = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()


def _write_env(path: Path, *, access: str, refresh: str, expires: str) -> None:
    path.write_text(
        f"TWITTER_OAUTH2_ACCESS_TOKEN={access}\n"
        f"TWITTER_OAUTH2_REFRESH_TOKEN={refresh}\n"
        f"TWITTER_OAUTH2_EXPIRES_AT={expires}\n",
        encoding="utf-8",
    )


def _make_oauth_manager(
    new_access: str = "new-access",
    new_refresh: str = "new-refresh",
    *,
    call_counter: list[int] | None = None,
) -> MagicMock:
    """Return a mock OAuthManager whose refresh_token() records calls."""

    def _refresh(token: str) -> tuple[TokenInfo | None, str | None]:
        if call_counter is not None:
            call_counter.append(1)
        return (
            TokenInfo(
                token=new_access,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
                refresh_token=new_refresh,
            ),
            None,
        )

    manager = MagicMock()
    manager.refresh_token.side_effect = _refresh
    return manager


# ---------------------------------------------------------------------------
# Unit tests
# ---------------------------------------------------------------------------


def test_refresh_expired_token(tmp_path: Path) -> None:
    """Expired token triggers one network refresh and persists new tokens."""
    env = tmp_path / ".env"
    _write_env(env, access="old-access", refresh="old-refresh", expires=_EXPIRED)

    calls: list[int] = []
    manager = _make_oauth_manager("new-access", "new-refresh", call_counter=calls)

    token_info, error = refresh_twitter_token_if_needed(manager, env)

    assert error is None
    assert token_info is not None
    assert token_info.token == "new-access"
    assert token_info.refresh_token == "new-refresh"
    assert len(calls) == 1

    # Verify persisted to .env
    content = env.read_text()
    assert "TWITTER_OAUTH2_ACCESS_TOKEN=new-access" in content
    assert "TWITTER_OAUTH2_REFRESH_TOKEN=new-refresh" in content


def test_valid_token_skips_network_call(tmp_path: Path) -> None:
    """Non-expired token returns persisted state without a network call."""
    env = tmp_path / ".env"
    _write_env(env, access="good-access", refresh="good-refresh", expires=_FUTURE)

    calls: list[int] = []
    manager = _make_oauth_manager(call_counter=calls)

    token_info, error = refresh_twitter_token_if_needed(manager, env)

    assert error is None
    assert token_info is not None
    assert token_info.token == "good-access"
    assert len(calls) == 0  # no network call


def test_missing_env_tokens_returns_error(tmp_path: Path) -> None:
    """Missing tokens in .env return an error without a network call."""
    env = tmp_path / ".env"
    env.write_text("# empty\n")

    manager = _make_oauth_manager()
    token_info, error = refresh_twitter_token_if_needed(manager, env)

    assert token_info is None
    assert error is not None
    manager.refresh_token.assert_not_called()


def test_refresh_error_propagates(tmp_path: Path) -> None:
    """Network error from refresh_token() is returned as an error string."""
    env = tmp_path / ".env"
    _write_env(env, access="old-access", refresh="old-refresh", expires=_EXPIRED)

    manager = MagicMock()
    manager.refresh_token.return_value = (None, "Token refresh failed: 400 Bad Request")

    token_info, error = refresh_twitter_token_if_needed(manager, env)

    assert token_info is None
    assert "400 Bad Request" in (error or "")


def test_failed_save_is_an_error_not_a_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refresh whose save fails reports an error (gptme/gptme-contrib#3786).

    The old refresh token is spent once the endpoint answers, so returning
    success would leave .env holding a token the next process cannot use.
    """
    from gptmail.communication_utils.auth import token_storage

    env = tmp_path / ".env"
    _write_env(env, access="old-access", refresh="old-refresh", expires=_EXPIRED)
    for key in (
        "TWITTER_OAUTH2_ACCESS_TOKEN",
        "TWITTER_OAUTH2_REFRESH_TOKEN",
        "TWITTER_OAUTH2_EXPIRES_AT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(token_storage, "_write_env_atomically", lambda *_: False)

    manager = _make_oauth_manager("new-access", "new-refresh")
    token_info, error = refresh_twitter_token_if_needed(manager, env)

    assert token_info is None
    assert error is not None
    assert "could not save" in error
    assert "new-refresh" not in error and "new-access" not in error
    assert "TWITTER_OAUTH2_REFRESH_TOKEN=old-refresh" in env.read_text()


def test_concurrent_refresh_only_one_network_call(tmp_path: Path) -> None:
    """Two threads racing to refresh cause exactly one network call.

    This is the core invariant for rotating single-use refresh tokens.
    The second thread acquires the lock after the first has already written
    the new tokens and finds the token is no longer expired.
    """
    env = tmp_path / ".env"
    _write_env(env, access="old-access", refresh="old-refresh", expires=_EXPIRED)

    calls: list[int] = []
    results: list[tuple[TokenInfo | None, str | None]] = []
    lock = threading.Lock()

    def _worker() -> None:
        manager = _make_oauth_manager("new-access", "new-refresh", call_counter=calls)
        result = refresh_twitter_token_if_needed(manager, env)
        with lock:
            results.append(result)

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    # Both callers got a valid token
    assert len(results) == 2
    for token_info, error in results:
        assert error is None
        assert token_info is not None
        assert token_info.token == "new-access"

    # Exactly one network refresh occurred
    assert len(calls) == 1, f"Expected 1 network call, got {len(calls)}"


def test_token_refresh_lock_is_exclusive(tmp_path: Path) -> None:
    """Verify the lock actually blocks: second entrant waits for first."""
    env = tmp_path / ".env"
    env.touch()

    order: list[str] = []
    lock = threading.Lock()

    def _first() -> None:
        with token_refresh_lock(env):
            with lock:
                order.append("first-in")
            # Hold the lock while second thread tries to enter
            threading.Event().wait(timeout=0.05)
            with lock:
                order.append("first-out")

    def _second() -> None:
        # Give first thread time to acquire the lock
        threading.Event().wait(timeout=0.02)
        with token_refresh_lock(env):
            with lock:
                order.append("second-in")

    t1 = threading.Thread(target=_first)
    t2 = threading.Thread(target=_second)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    # second-in must come after first-out (i.e., lock was actually exclusive)
    assert order.index("first-out") < order.index(
        "second-in"
    ), f"Lock was not exclusive; order: {order}"


# ---------------------------------------------------------------------------
# Lock file must not follow symlinks
# ---------------------------------------------------------------------------


def test_token_refresh_lock_does_not_truncate_symlink_target(tmp_path: Path) -> None:
    """A planted lock-file symlink must neither be followed nor truncate its target."""
    env_path = tmp_path / ".env"
    victim = tmp_path / "victim.txt"
    victim.write_text("precious", encoding="utf-8")
    (tmp_path / ".twitter-oauth-refresh.lock").symlink_to(victim)

    with pytest.raises(OSError):
        with token_refresh_lock(env_path):
            pytest.fail("lock must not be granted through a symlink")

    assert victim.read_text(encoding="utf-8") == "precious"


def test_token_refresh_lock_file_is_owner_only(tmp_path: Path) -> None:
    """The lock file is created 0600 regardless of the process umask."""
    import os
    import stat

    old = os.umask(0)
    try:
        with token_refresh_lock(tmp_path / ".env"):
            pass
    finally:
        os.umask(old)

    mode = stat.S_IMODE((tmp_path / ".twitter-oauth-refresh.lock").stat().st_mode)
    assert mode == 0o600
