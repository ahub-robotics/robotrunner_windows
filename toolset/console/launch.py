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


# Claves de ``params`` que traen la petición en lenguaje natural del proceso a ejecutar.
REQUEST_KEYS = ("request", "peticion", "petición", "Request", "REQUEST")
# Archivo de secretos de la máquina del robot (fuera del repo, sobrevive a cada git pull).
DEFAULT_ENV_FILE = "~/Robot/rpa-agent.env"


def launch_request(launch: Mapping[str, Any] | None) -> str | None:
    """Petición del proceso que la consola manda en ``params`` (None si no viene)."""
    params = (launch or {}).get("params")
    if not isinstance(params, Mapping):
        return None
    for key in REQUEST_KEYS:
        value = params.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def form_default_request(form_model: Any) -> str | None:
    """Valor por defecto del campo ``request`` en el formulario (XML de formBuilder) del robot."""
    if not isinstance(form_model, str) or "<" not in form_model:
        return None
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(form_model)
    except ET.ParseError:
        return None
    for field in root.iter("field"):
        if (field.get("name") or "").strip() not in REQUEST_KEYS:
            continue
        # text: atributo value; textarea: value o el texto del nodo.
        value = field.get("value") or field.text or ""
        if value.strip():
            return value.strip()
    return None


def resolve_launch_request(launch: Mapping[str, Any] | None, environ: dict | None = None,
                           client: Any = None) -> tuple[str | None, str | None, str | None]:
    """``(petición, origen, motivo)``: de ``params`` o, si falta, del valor por defecto del formulario.

    Una ejecución creada por la API de la consola llega sin ``params`` (el campo ``Data`` es de
    solo lectura), así que se consulta ``GET /api/robots/{RobotId}/`` con la conexión del
    argumento de arranque. ``origen`` es ``"params"`` o ``"form_default"``; sin petición,
    ``motivo`` explica por qué.
    """
    request = launch_request(launch)
    if request:
        return request, "params", None
    environ = os.environ if environ is None else environ
    robot_id = str((launch or {}).get("RobotId") or environ.get("ROBOT_CONSOLE_ROBOT_ID") or "").strip()
    if not robot_id or robot_id == "None":
        return None, None, "No hay RobotId para consultar el formulario del robot."
    try:
        if client is None:
            from .client import ConsoleClient

            url, token = environ.get("ROBOT_CONSOLE_URL"), environ.get("ROBOT_CONSOLE_TOKEN")
            if not url or not token:
                return None, None, "Falta la URL o el token de Robot Console para leer el formulario."
            client = ConsoleClient(url=url, token=token, timeout=20.0, max_retries=2)
        robot = client.request("GET", f"/api/robots/{robot_id}/")
    except Exception as exc:  # noqa: BLE001 - se informa sin abortar el arranque
        return None, None, f"No se pudo leer el robot {robot_id} de la consola: {type(exc).__name__}"
    form_model = robot.get("formModel") if isinstance(robot, Mapping) else None
    request = form_default_request(form_model)
    if not request:
        return None, None, (f"El formulario del robot {robot_id} no tiene un campo 'request' "
                            "con valor por defecto.")
    return request, "form_default", None


def load_robot_env(environ: dict | None = None) -> str | None:
    """Carga los secretos de la máquina: ``RPA_ENV_FILE`` o ``~/Robot/rpa-agent.env``.

    No pisa variables ya definidas. Devuelve la ruta cargada o None si no existe.
    """
    environ = os.environ if environ is None else environ
    path = os.path.expanduser(environ.get("RPA_ENV_FILE") or DEFAULT_ENV_FILE)
    if not os.path.isfile(path):
        return None
    from dotenv import dotenv_values

    for key, value in dotenv_values(path).items():
        if value is not None and key not in environ:
            environ[key] = value
    return path
