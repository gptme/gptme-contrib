"""User configuration: extra log roots and bundle directories.

Read from ``$GPTME_SESSIONS_CONFIG``, else ``gptme-sessions/config.toml`` in the
XDG config dir. Without a file nothing changes. Configured roots are scanned in
addition to a harness's default root, so one host can cover sessions copied from
others; ``--root`` still replaces both.
"""

from __future__ import annotations

import logging
import os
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
class Config:
    roots: dict[str, list[Path]] = field(default_factory=dict)
    # The machine that the sessions in a root came from, where the file says so.
    hosts: dict[Path, str] = field(default_factory=dict)
    archives: list[Path] = field(default_factory=list)
    # Configured directories that are not available now, such as an unmounted disk.
    missing: list[Path] = field(default_factory=list)


def config_path() -> Path:
    override = os.environ.get(CONFIG_ENV)
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return Path(base).expanduser() / "gptme-sessions" / "config.toml"


def load_config() -> Config:
    """The parsed configuration; an empty one if there is no file."""
    path = config_path()
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return Config()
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
    return _parse(data, path)


def _parse(data: dict[str, Any], path: Path) -> Config:
    # A misspelled key would silently leave a host's sessions out.
    if unknown := sorted(data.keys() - {"roots", "archives"}):
        raise ConfigError(f"{path}: unknown key {', '.join(unknown)}")
    config = Config()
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
    return config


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


def _directory(value: object, path: Path) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{path}: expected a directory path, got {value!r}")
    directory = Path(os.path.expanduser(value.strip()))
    if not directory.is_absolute():
        raise ConfigError(f"{path}: {value!r} must be an absolute path or start with ~")
    return directory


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


def configured_hosts() -> dict[Path, str]:
    """The host named for a root, by its resolved path."""
    return {root.resolve(): host for root, host in _load_or_warn().hosts.items()}
