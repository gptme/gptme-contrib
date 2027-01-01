"""User configuration: extra log roots, bundle directories and behavior counters.

Read from ``$GPTME_SESSIONS_CONFIG``, else ``gptme-sessions/config.toml`` in the
XDG config dir. Without a file nothing changes. Configured roots are scanned in
addition to a harness's default root, so one host can cover sessions copied from
others; ``--root`` still replaces both.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

CONFIG_ENV = "GPTME_SESSIONS_CONFIG"

# Harness names accepted by ``--root`` and by ``[[roots]]``.
ROOT_HARNESSES = ("gptme", "claude-code", "codex", "copilot-cli", "pi", "agy")


# Harness homes keep their sessions in this directory.
_SESSIONS_IN = {"claude-code": "projects", "codex": "sessions"}


class ConfigError(ValueError):
    """The configuration file cannot be read or is invalid."""


@dataclass(frozen=True)
class BehaviorConfig:
    """``[behavior]``: whether a session gets a row of behavior counters, and an
    agent's own phrases. A pattern that is not set keeps the default."""

    enabled: bool = True
    # Two groups: hour and minute (UTC) the session should end by.
    deadline_pattern: str | None = None
    # A command that looks at the agent's task queue.
    queue_pattern: str | None = None
    # One group: the minutes a session has, where the prompt names no clock time.
    duration_pattern: str | None = None


@dataclass(frozen=True)
class Config:
    roots: dict[str, list[Path]] = field(default_factory=dict)
    # The machine that the sessions in a root came from, where the file says so.
    hosts: dict[Path, str] = field(default_factory=dict)
    archives: list[Path] = field(default_factory=list)
    # Configured directories that are not available now, such as an unmounted disk.
    missing: list[Path] = field(default_factory=list)
    behavior: BehaviorConfig = field(default_factory=BehaviorConfig)
    launch_ledgers: list[Path] = field(default_factory=list)


def config_path() -> Path:
    override = os.environ.get(CONFIG_ENV)
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return Path(base).expanduser() / "gptme-sessions" / "config.toml"


def load_config() -> Config:
    """The parsed configuration; an empty one if there is no file."""
    path = config_path()
    return _parse(_read_config(path), path)


def _read_config(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib  # type: ignore[no-redef]
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    return data


def _parse(data: dict[str, Any], path: Path) -> Config:
    # A misspelled key would silently leave a host's sessions out.
    if unknown := sorted(data.keys() - {"roots", "archives", "launch_ledgers", "behavior"}):
        raise ConfigError(f"{path}: unknown key {', '.join(unknown)}")
    config = Config(behavior=_behavior(data.get("behavior", {}), path))
    entries = data.get("roots", [])
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise ConfigError(f"{path}: roots must be written as [[roots]] tables")
    for entry in entries:
        if entry.keys() - {"host"} != {"harness", "path"}:
            raise ConfigError(
                f"{path}: each [[roots]] needs 'harness' and 'path', and can have 'host'"
            )
        harness = entry["harness"]
        if harness not in ROOT_HARNESSES:
            raise ConfigError(
                f"{path}: unknown harness {harness!r}; choose from {', '.join(ROOT_HARNESSES)}"
            )
        directory = _directory(entry["path"], path)
        child = _SESSIONS_IN.get(harness)
        if child and _is_dir(directory / child):
            # Watching the parent would not notice that the child is gone.
            raise ConfigError(f"{path}: use {directory / child} instead of {directory}")
        if (host := entry.get("host")) is not None:
            if not isinstance(host, str) or not host.strip():
                raise ConfigError(f"{path}: host must be a name, got {host!r}")
            config.hosts[directory] = host.strip()
        if _has_entries(directory):
            config.roots.setdefault(harness, []).append(directory)
        else:
            config.missing.append(directory)
    archives = data.get("archives", [])
    if not isinstance(archives, list):
        raise ConfigError(f"{path}: archives must be a list of directories")
    for value in archives:
        directory = _directory(value, path)
        (config.archives if _is_dir(directory) else config.missing).append(directory)
    config.launch_ledgers.extend(_launch_ledgers(data.get("launch_ledgers", []), path))
    return config


def _launch_ledgers(ledgers: object, path: Path) -> list[Path]:
    if not isinstance(ledgers, list) or not all(isinstance(p, str) and p.strip() for p in ledgers):
        raise ConfigError(f"{path}: launch_ledgers must be a list of file paths")
    return [_file(value, path) for value in ledgers]


def _behavior(data: object, path: Path) -> BehaviorConfig:
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: behavior must be written as a [behavior] table")
    groups_needed = {
        "deadline_pattern": (2, "2 groups: hour and minute"),
        "queue_pattern": (0, ""),
        "duration_pattern": (1, "a group: the minutes"),
    }
    if unknown := sorted(data.keys() - {"enabled", *groups_needed}):
        raise ConfigError(f"{path}: unknown key in [behavior]: {', '.join(unknown)}")
    if not isinstance(data.get("enabled", True), bool):
        raise ConfigError(f"{path}: behavior.enabled must be true or false")
    for key, (groups, what) in groups_needed.items():
        if (value := data.get(key)) is None:
            continue
        try:
            found = re.compile(value).groups
        except (re.error, TypeError, OverflowError) as exc:
            raise ConfigError(f"{path}: behavior.{key} is not a pattern: {exc}") from exc
        if found < groups:
            raise ConfigError(f"{path}: behavior.{key} needs {what}")
    return BehaviorConfig(**data)


def _is_dir(directory: Path) -> bool:
    try:
        return directory.is_dir()
    except OSError:  # a parent that is not accessible, or a dropped network mount
        return False


def _has_entries(directory: Path) -> bool:
    """False for a missing, unreadable or empty directory, such as a bare mount point."""
    try:
        with os.scandir(directory) as entries:
            return any(True for _ in entries)
    except OSError:
        return False


def _absolute_path(value: object, path: Path, what: str) -> Path:
    """A configured path of *what*. Existence is the caller's business, not this check's.

    Neither a directory nor a file is required to exist here: an unmounted disk is a
    normal state for a roots entry, and a server's launch ledger may not have synced.
    """
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{path}: expected an absolute {what} path, got {value!r}")
    configured = Path(os.path.expanduser(value.strip()))
    if not configured.is_absolute():
        raise ConfigError(f"{path}: {value!r} must be an absolute path or start with ~")
    return configured


def _directory(value: object, path: Path) -> Path:
    return _absolute_path(value, path, "directory")


def _file(value: object, path: Path) -> Path:
    return _absolute_path(value, path, "file")


def _load_or_warn() -> Config:
    """The configuration, or an empty one if the file has a mistake.

    Discovery is also used as a library, where a mistake in this file must not
    break a lookup: it is logged, and the defaults still apply. ``index`` calls
    :func:`load_config` itself and stops.
    """
    try:
        return load_config()
    except ConfigError as exc:
        logger.warning("Ignoring the gptme-sessions config file: %s", exc)
        return Config()


def configured_roots(harness: str) -> list[Path]:
    """Extra roots for *harness* that are available now."""
    return _load_or_warn().roots.get(harness, [])


def configured_launch_ledgers() -> list[Path]:
    """Extra launch ledgers, kept across index runs alongside the local ledger."""
    # Library callers with explicit transcript paths do not depend on configured roots.
    # Validate the ledger setting without making those unrelated settings mandatory.
    path = config_path()
    return _launch_ledgers(_read_config(path).get("launch_ledgers", []), path)


def configured_hosts() -> dict[Path, str]:
    """The host named for a root, by its resolved path."""
    return {root.resolve(): host for root, host in _load_or_warn().hosts.items()}
