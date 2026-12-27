"""User configuration: extra log roots and bundle directories.

Read from ``$GPTME_SESSIONS_CONFIG``, else ``gptme-sessions/config.toml`` in the
XDG config dir. Without a file nothing changes. Configured roots are scanned in
addition to a harness's default root, so one host can cover sessions copied from
others; ``--root`` still replaces both.
"""

from __future__ import annotations

import glob
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CONFIG_ENV = "GPTME_SESSIONS_CONFIG"

# Harness names accepted by ``--root`` and by ``[[roots]]``.
ROOT_HARNESSES = ("gptme", "claude-code", "codex", "copilot-cli", "pi", "agy")


class ConfigError(ValueError):
    """The configuration file cannot be read or is invalid."""


@dataclass(frozen=True)
class Config:
    roots: dict[str, list[Path]] = field(default_factory=dict)
    archives: list[Path] = field(default_factory=list)
    # Configured directories that do not exist now, such as an unmounted disk.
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
        if entry.keys() != {"harness", "path"}:
            raise ConfigError(f"{path}: each [[roots]] needs exactly 'harness' and 'path'")
        harness = entry["harness"]
        if harness not in ROOT_HARNESSES:
            raise ConfigError(
                f"{path}: unknown harness {harness!r}; choose from {', '.join(ROOT_HARNESSES)}"
            )
        for directory in _expand(entry["path"], path, config.missing):
            config.roots.setdefault(harness, []).append(directory)
    archives = data.get("archives", [])
    if not isinstance(archives, list):
        raise ConfigError(f"{path}: archives must be a list of directories")
    for value in archives:
        config.archives.extend(_expand(value, path, config.missing))
    return config


def _expand(value: object, path: Path, missing: list[Path]) -> list[Path]:
    """Existing directories named by *value* (``~`` and globs ok); others go to *missing*."""
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{path}: expected a directory path, got {value!r}")
    pattern = os.path.expanduser(value.strip())
    if not os.path.isabs(pattern):
        raise ConfigError(f"{path}: {value!r} must be an absolute path or start with ~")
    if os.path.isdir(pattern):
        return [Path(pattern)]
    if found := [Path(m) for m in sorted(glob.glob(pattern)) if os.path.isdir(m)]:
        return found
    missing.append(Path(pattern))
    return []


def configured_roots(harness: str) -> list[Path]:
    """Extra roots for *harness* that exist now."""
    return list(load_config().roots.get(harness, ()))
