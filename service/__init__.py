"""Robot Runner unattended RDP session service.

Public entry points::

    from service import RobotSessionManager, load_config

    manager = RobotSessionManager(load_config())
    execution = manager.start_execution(...)

The Windows service host lives in :mod:`service.robot_runner_service` and is
imported lazily so that ``import service`` works without pywin32.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .config import CONFIG_ENV_VAR, find_config_file, load_config  # noqa: F401
from .locks import LockInfo, LockManager  # noqa: F401
from .logging_setup import configure_logging, get_logger, log_event  # noqa: F401
from .session_orchestrator import Execution, RobotSessionManager  # noqa: F401
from .state_store import ExecutionStateStore  # noqa: F401

if TYPE_CHECKING:  # pragma: no cover
    from .control_channel import ControlClient, ControlServer  # noqa: F401
    from .robot_runner_service import (  # noqa: F401
        RobotRunnerRdpService,
        ServiceRuntime,
    )

_LAZY = {
    "ControlServer": ("service.control_channel", "ControlServer"),
    "ControlClient": ("service.control_channel", "ControlClient"),
    "RobotRunnerRdpService": ("service.robot_runner_service",
                              "RobotRunnerRdpService"),
    "ServiceRuntime": ("service.robot_runner_service", "ServiceRuntime"),
}


def __getattr__(name: str) -> Any:
    if name in _LAZY:
        import importlib

        module_name, attribute = _LAZY[name]
        return getattr(importlib.import_module(module_name), attribute)
    raise AttributeError(f"module 'service' has no attribute {name!r}")


__all__ = [
    "CONFIG_ENV_VAR",
    "Execution",
    "ExecutionStateStore",
    "LockInfo",
    "LockManager",
    "RobotSessionManager",
    "configure_logging",
    "find_config_file",
    "get_logger",
    "load_config",
    "log_event",
    *_LAZY,
]
