"""Arranque desde Robot Console.

El runner de la consola lanza el robot como ``python main.py "{'RobotId': ..., 'url': ...,
'token': ..., 'ExecutionId': ..., 'params': {...}}"`` (OrchestratorAPI.get_args de
robot-manager). ``apply_launch_arguments`` lee ese argumento sin evaluarlo como código y deja
la conexión en variables de entorno del proceso, que es donde la lee el agente ``console``.
"""
from __future__ import annotations

import ast
import json
import os
from typing import Any, Mapping

ENV = {"url": "ROBOT_CONSOLE_URL", "token": "ROBOT_CONSOLE_TOKEN", "RobotId": "ROBOT_CONSOLE_ROBOT_ID",
       "ExecutionId": "ROBOT_CONSOLE_EXECUTION_ID"}


def parse_launch_argument(argument: str) -> dict[str, Any] | None:
    """Dict de arranque de la consola, o None si el argumento no lo es."""
    text = (argument or "").strip()
    if not text.startswith("{"):
        return None
    for parser in (json.loads, ast.literal_eval):
        try:
            value = parser(text)
        except (ValueError, SyntaxError):
            continue
        if isinstance(value, dict) and ({"RobotId", "ExecutionId"} & set(value)):
            return value
    return None


def apply_launch_arguments(argv: list[str], environ: dict | None = None) -> dict[str, Any] | None:
    """Si argv[1] es el dict de arranque, exporta la conexión y devuelve los datos (sin token)."""
    environ = os.environ if environ is None else environ
    data = parse_launch_argument(argv[1]) if len(argv) > 1 else None
    if data is None:
        return None
    for key, name in ENV.items():
        if data.get(key) not in (None, "", "None"):
            environ[name] = str(data[key])
    params = data.get("params")
    if isinstance(params, Mapping):
        environ["ROBOT_CONSOLE_PARAMS"] = json.dumps(dict(params), ensure_ascii=False, default=str)
    return {key: value for key, value in data.items() if key != "token"}
