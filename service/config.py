"""Load :class:`models.config.RunnerConfig` from YAML or JSON.

Search order for the configuration file:

1. the explicit path passed to :func:`load_config`;
2. ``%ROBOT_RUNNER_RDP_CONFIG%``;
3. ``%ProgramData%\\RobotRunner\\rdp_session.yaml``;
4. ``<repo>/config/rdp_session.yaml``;
5. built-in defaults (with a warning).

The file must never contain credentials -- :func:`load_config` rejects it if it
does, which is cheap insurance against someone pasting a password into YAML.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Mapping, Optional

from models.config import RunnerConfig
from models.errors import ConfigurationError
from security.redaction import is_secret_key

__all__ = [
    "CONFIG_ENV_VAR",
    "DEFAULT_CONFIG_FILENAME",
    "candidate_config_paths",
    "find_config_file",
    "load_config",
    "load_mapping",
]

logger = logging.getLogger("robot_runner.rdp.config")

CONFIG_ENV_VAR = "ROBOT_RUNNER_RDP_CONFIG"
DEFAULT_CONFIG_FILENAME = "rdp_session.yaml"

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def candidate_config_paths() -> "list[str]":
    """Return the paths that :func:`find_config_file` will try, in order."""
    paths: list[str] = []
    from_env = os.environ.get(CONFIG_ENV_VAR)
    if from_env:
        paths.append(from_env)
    program_data = os.environ.get("ProgramData", r"C:\ProgramData")
    paths.append(os.path.join(program_data, "RobotRunner", DEFAULT_CONFIG_FILENAME))
    paths.append(os.path.join(_REPO_ROOT, "config", DEFAULT_CONFIG_FILENAME))
    paths.append(os.path.join(_REPO_ROOT, "config", "rdp_session.example.yaml"))
    return paths


def find_config_file() -> Optional[str]:
    """Return the first existing candidate path, or ``None``."""
    for path in candidate_config_paths():
        if path and os.path.isfile(path):
            return path
    return None


def _parse_yaml(text: str, path: str) -> Any:
    try:
        import yaml  # type: ignore
    except ImportError as exc:
        raise ConfigurationError(
            "PyYAML is required to read YAML configuration; "
            "install it with 'pip install PyYAML' or use a .json file",
            details={"path": path},
            cause=exc,
        ) from exc
    try:
        return yaml.safe_load(text)
    except Exception as exc:  # noqa: BLE001 - yaml.YAMLError and friends
        raise ConfigurationError(
            "the configuration file is not valid YAML",
            details={"path": path, "error": str(exc)},
            cause=exc,
        ) from exc


def load_mapping(path: str) -> "dict[str, Any]":
    """Read a YAML/JSON configuration file into a plain mapping."""
    if not os.path.isfile(path):
        raise ConfigurationError("configuration file not found", details={"path": path})
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError as exc:
        raise ConfigurationError(
            "could not read the configuration file",
            details={"path": path, "error": str(exc)},
            cause=exc,
        ) from exc

    if path.lower().endswith(".json"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConfigurationError(
                "the configuration file is not valid JSON",
                details={"path": path, "error": str(exc)},
                cause=exc,
            ) from exc
    else:
        data = _parse_yaml(text, path)

    if data is None:
        return {}
    if not isinstance(data, Mapping):
        raise ConfigurationError(
            "the configuration root must be a mapping",
            details={"path": path, "got": type(data).__name__},
        )
    return dict(data)


def _reject_secrets(data: Mapping[str, Any], path: str, *, prefix: str = "") -> None:
    """Fail loudly if the configuration file carries anything secret-looking.

    Only *scalar* values are rejected.  A mapping or list under a
    secret-sounding key is a structural section (``credentials:`` holds the
    backend selection, not a password), so we recurse into it instead.
    """
    for key, value in data.items():
        location = f"{prefix}{key}"
        if isinstance(value, Mapping):
            _reject_secrets(value, path, prefix=f"{location}.")
            continue
        if isinstance(value, (list, tuple)):
            continue
        if is_secret_key(key) and value not in (None, "", False):
            raise ConfigurationError(
                "the configuration file must not contain credentials; register "
                "them with the credential store instead",
                details={"path": path, "key": location},
            )


def load_config(path: Optional[str] = None, *,
                allow_defaults: bool = True) -> RunnerConfig:
    """Load and validate the runner configuration."""
    resolved = path or find_config_file()

    if resolved is None:
        if not allow_defaults:
            raise ConfigurationError(
                "no configuration file found",
                details={"searched": candidate_config_paths()},
            )
        logger.warning(
            "no RDP session configuration file found; using built-in defaults",
            extra={"event": "config.defaults",
                   "detail": {"searched": candidate_config_paths()}},
        )
        return RunnerConfig()

    data = load_mapping(resolved)
    _reject_secrets(data, resolved)
    config = RunnerConfig.from_mapping(data, source_path=resolved)
    logger.info(
        "configuration loaded",
        extra={"event": "config.loaded", "detail": {"path": resolved}},
    )
    return config
