"""Tests for token_storage module — atomic batch saves."""

from pathlib import Path

import pytest
from gptmail.communication_utils.auth.token_storage import (
    save_token_to_env,
    save_tokens_to_env,
)


def test_save_tokens_to_env_creates_file(tmp_path: Path) -> None:
    """save_tokens_to_env creates .env with all tokens in one write."""
    env_path = tmp_path / ".env"
    result = save_tokens_to_env(
        {"TOKEN_A": "val_a", "TOKEN_B": "val_b"},
        env_path=env_path,
        comment="test tokens",
    )
    assert result is True
    content = env_path.read_text()
    assert "TOKEN_A=val_a" in content
    assert "TOKEN_B=val_b" in content


def test_save_tokens_to_env_updates_existing(tmp_path: Path) -> None:
    """save_tokens_to_env updates existing keys in-place."""
    env_path = tmp_path / ".env"
    env_path.write_text("TOKEN_A=old_a\nTOKEN_B=old_b\n")
    result = save_tokens_to_env(
        {"TOKEN_A": "new_a", "TOKEN_B": "new_b"},
        env_path=env_path,
    )
    assert result is True
    content = env_path.read_text()
    assert "TOKEN_A=new_a" in content
    assert "TOKEN_B=new_b" in content
    assert "old_a" not in content
    assert "old_b" not in content


def test_save_tokens_to_env_preserves_other_lines(tmp_path: Path) -> None:
    """save_tokens_to_env doesn't clobber unrelated env vars."""
    env_path = tmp_path / ".env"
    env_path.write_text("UNRELATED=keep_me\nTOKEN_A=old\n")
    save_tokens_to_env({"TOKEN_A": "new"}, env_path=env_path)
    content = env_path.read_text()
    assert "UNRELATED=keep_me" in content
    assert "TOKEN_A=new" in content


def test_append_to_file_without_final_newline(tmp_path: Path) -> None:
    """An appended token must not join the last variable of a hand-edited file."""
    env_path = tmp_path / ".env"
    env_path.write_text("KEEP=me")
    assert save_token_to_env("TOKEN_A", "a", env_path=env_path) is True
    assert env_path.read_text() == "KEEP=me\nTOKEN_A=a\n"

    env_path.write_text("KEEP=me")
    assert save_tokens_to_env({"TOKEN_A": "a", "TOKEN_B": "b"}, env_path=env_path) is True
    assert env_path.read_text() == "KEEP=me\nTOKEN_A=a\nTOKEN_B=b\n"


def test_save_tokens_to_env_mixed_update_and_append(tmp_path: Path) -> None:
    """Some tokens exist (updated), some are new (appended)."""
    env_path = tmp_path / ".env"
    env_path.write_text("TOKEN_A=old_a\n")
    save_tokens_to_env(
        {"TOKEN_A": "new_a", "TOKEN_B": "new_b"},
        env_path=env_path,
    )
    content = env_path.read_text()
    assert "TOKEN_A=new_a" in content
    assert "TOKEN_B=new_b" in content


def test_save_tokens_to_env_atomic_vs_separate(tmp_path: Path) -> None:
    """Atomic batch save produces same result as separate saves."""
    # Batch save
    env_batch = tmp_path / "batch.env"
    env_batch.write_text("X=1\n")
    save_tokens_to_env({"A": "1", "B": "2", "C": "3"}, env_path=env_batch)

    # Separate saves
    env_sep = tmp_path / "separate.env"
    env_sep.write_text("X=1\n")
    save_token_to_env("A", "1", env_path=env_sep)
    save_token_to_env("B", "2", env_path=env_sep)
    save_token_to_env("C", "3", env_path=env_sep)

    # Both should have the same keys (order may differ)
    batch_keys = {
        line.split("=")[0]
        for line in env_batch.read_text().splitlines()
        if "=" in line and not line.startswith("#")
    }
    sep_keys = {
        line.split("=")[0]
        for line in env_sep.read_text().splitlines()
        if "=" in line and not line.startswith("#")
    }
    assert batch_keys == sep_keys


def test_save_tokens_empty_dict(tmp_path: Path) -> None:
    """Empty dict is a no-op (file unchanged)."""
    env_path = tmp_path / ".env"
    env_path.write_text("KEEP=me\n")
    save_tokens_to_env({}, env_path=env_path)
    assert env_path.read_text() == "KEEP=me\n"


ORIGINAL_ENV = 'KEEP=me\nTOKEN=old\nAFTER="quoted"\n'


@pytest.mark.parametrize("name", ["TOKEN", "NEW_TOKEN"])
@pytest.mark.parametrize(
    "value",
    [
        "tok\nOTHER=1",
        "tok\rOTHER=1",
        "tok\r\nOTHER=1",
        "tok\n",
        "tok\x00",
        '"tok',  # an open quote swallows the lines after it
        "'tok",
        "tok${KEEP}",  # dotenv expands this
        "tok #cut",
        "tok\u2028OTHER=1",
        "tok$(id)",  # a shell running `source .env` would run this
        "tok`id`",
        "tok;touch PWNED",
        "tok&touch PWNED",
        "tok|touch PWNED",
        "tok<PWNED",
        "tok>PWNED",
        "tok$HOME",
        "tok*",
        "~root",  # a shell would read a home directory here
        "tok:~root",
    ],
)
def test_value_that_is_not_one_plain_assignment_is_refused(
    tmp_path: Path, name: str, value: str
) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text(ORIGINAL_ENV)

    assert save_token_to_env(name, value, env_path=env_path) is False
    # One bad value stops the whole batch, so no half-updated token set is left.
    assert save_tokens_to_env({"GOOD": "ok", name: value}, env_path=env_path) is False

    assert env_path.read_text() == ORIGINAL_ENV


@pytest.mark.parametrize("name", ["A\nOTHER", "A=1\nB", "", "1A", "A B", "A\n"])
def test_invalid_variable_name_is_refused(tmp_path: Path, name: str) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text(ORIGINAL_ENV)
    assert save_token_to_env(name, "tok", env_path=env_path) is False
    assert save_tokens_to_env({name: "tok"}, env_path=env_path) is False
    assert env_path.read_text() == ORIGINAL_ENV


def test_multi_line_comment_is_refused(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text(ORIGINAL_ENV)
    assert save_token_to_env("NEW", "tok", env_path, comment="note\nOTHER=1") is False
    assert env_path.read_text() == ORIGINAL_ENV


def test_refusal_does_not_log_the_value(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    save_token_to_env("TOKEN", "hidden-part\nX=1", env_path=tmp_path / ".env")
    assert "TOKEN" in caplog.text
    assert "hidden-part" not in caplog.text


@pytest.mark.parametrize(
    "value",
    [
        "",
        "abc-._~+/123==",
        "bXl0b2tlbg:1700000000000:1:0:at:1",
        "1//0gAbC-dEf_123",
        "abc.def_ghi-JKL~mno+pqr/stu=vwx:yz,0@1%2",
        "2026-01-02T03:04:05.678901+00:00",
    ],
)
def test_real_token_shapes_read_back_unchanged(tmp_path: Path, value: str) -> None:
    dotenv = pytest.importorskip("dotenv")
    env_path = tmp_path / ".env"
    env_path.write_text(ORIGINAL_ENV)
    assert save_token_to_env("TOKEN", value, env_path=env_path) is True
    assert dotenv.dotenv_values(env_path) == {
        "KEEP": "me",
        "TOKEN": value,
        "AFTER": "quoted",
    }
