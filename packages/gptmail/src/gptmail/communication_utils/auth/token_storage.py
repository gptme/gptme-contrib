"""Token storage utilities for managing authentication tokens in .env files."""

import logging
import re
import shutil
import tempfile
from pathlib import Path
from typing import List

logger = logging.getLogger(__name__)

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Characters tokens are made of. The .env file is also read by shells with
# ``source``, so quotes, ``$``, backticks, ``; & | < >``, spaces and line breaks
# stay out: they would start a command, a new assignment or an expansion. A shell
# also turns ``~`` into a home directory at the start of a value and after ``:``.
_ENV_VALUE = re.compile(r"(?!~)(?:(?!:~)[A-Za-z0-9._~+/=:,@%-])*")


def _env_assignment(token_name: str, token_value: str) -> str | None:
    """Return the .env line for a token, or None if it is not one plain assignment.

    Token values come from a server response, so they must not be able to change
    other variables or expand them (``${NAME}``) when the file is read back.
    """
    if not _ENV_NAME.fullmatch(token_name):
        logger.warning("Not saving to .env: invalid variable name %r", token_name)
        return None
    value = str(token_value)
    if not _ENV_VALUE.fullmatch(value):
        logger.warning("Not saving to .env: %s has characters no token uses", token_name)
        return None
    return f"{token_name}={value}\n"


def _read_env_lines(env_path: Path) -> List[str]:
    """Read lines from .env file, each ending in a newline."""
    try:
        with open(env_path, encoding="utf-8") as f:
            env_lines = f.readlines()
    except FileNotFoundError:
        return []
    # Otherwise an appended token would join the last variable's value.
    if env_lines and not env_lines[-1].endswith("\n"):
        env_lines[-1] += "\n"
    return env_lines


def _find_token_line_index(env_lines: List[str], token_name: str) -> int | None:
    """Find index of existing token line."""
    search_prefix = f"{token_name}="
    for i, line in enumerate(env_lines):
        if line.startswith(search_prefix):
            return i
    return None


def _write_env_atomically(env_path: Path, env_lines: List[str]) -> bool:
    """Write .env file atomically using temporary file."""
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", delete=False, dir=env_path.parent, prefix=".env.tmp", encoding="utf-8"
        ) as tmp_file:
            tmp_file.writelines(env_lines)
            tmp_path = Path(tmp_file.name)

        shutil.move(str(tmp_path), str(env_path))
        return True
    except Exception:
        if tmp_path and tmp_path.exists():
            tmp_path.unlink()
        return False


def save_token_to_env(
    token_name: str,
    token_value: str,
    env_path: Path | None = None,
    comment: str | None = None,
) -> bool:
    """Save or update a token in .env file.

    Args:
        token_name: Environment variable name (e.g., "TWITTER_OAUTH2_ACCESS_TOKEN")
        token_value: Token value to save
        env_path: Path to .env file (defaults to find_dotenv())
        comment: Optional comment to add before new tokens

    Returns:
        True if successful, False otherwise

    Example:
        >>> save_token_to_env("TWITTER_TOKEN", "abc123")
        True
    """
    return save_tokens_to_env({token_name: token_value}, env_path=env_path, comment=comment)


def save_tokens_to_env(
    tokens: dict[str, str],
    env_path: Path | None = None,
    comment: str | None = None,
) -> bool:
    """Save multiple tokens to .env file in a single atomic write.

    This avoids race conditions where partial writes leave the .env file
    in an inconsistent state (e.g., new access_token but stale expires_at).

    Args:
        tokens: Dict of {env_var_name: value} to save
        env_path: Path to .env file (defaults to find_dotenv())
        comment: Optional comment for newly appended tokens

    Returns:
        True if successful, False otherwise. Nothing is written if any name,
        value or comment could add further lines to the file.
    """
    new_lines: dict[str, str] = {}
    for token_name, token_value in tokens.items():
        line = _env_assignment(token_name, token_value)
        if line is None:
            return False
        new_lines[token_name] = line
    if comment and not comment.isprintable():
        logger.warning("Not saving to .env: the comment is not a single line")
        return False

    if env_path is None:
        try:
            from dotenv import find_dotenv
        except ImportError:
            raise ImportError(
                "python-dotenv is required when env_path is not provided. "
                "Install it with: pip install gptmail[oauth]"
            ) from None
        env_path_str = find_dotenv()
        if not env_path_str:
            return False
        env_path = Path(env_path_str)

    env_lines = _read_env_lines(env_path)

    for token_name, new_token_line in new_lines.items():
        token_line_idx = _find_token_line_index(env_lines, token_name)

        if token_line_idx is not None:
            env_lines[token_line_idx] = new_token_line
        else:
            if comment:
                env_lines.extend(["\n", f"# {comment}\n", new_token_line])
            else:
                env_lines.append(new_token_line)

    return _write_env_atomically(env_path, env_lines)
