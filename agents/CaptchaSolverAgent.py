"""Especialista visual de captchas, delegado por BrowserAgent o invocado por CLI."""
from __future__ import annotations

import argparse
from functools import lru_cache
import json
import os
import threading
from urllib.parse import urlsplit

from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from agents.utils.model_config import AgentModelConfigMiddleware, default_openrouter_model
from prompts.captcha_solver_prompts import SYSTEM_PROMPT
from toolset.browser.executor import BrowserExecutor


AGENT_ID = "captcha_solver"
# Solo se resuelven captchas en dominios autorizados: las demos de prueba y los que el
# usuario añada en configurable.captcha.allowed_domains (p. ej. un portal propio o uno
# donde el captcha forma parte legítima del proceso). Fuera de ellos un captcha es un
# bloqueo que requiere intervención humana: nunca se intenta esquivar un anti-bot ajeno.
SETTINGS_KEY = "captcha"
DEFAULT_ALLOWED_DOMAINS = ("2captcha.com",)
_SETTINGS = {"enabled", "allowed_domains"}
_TASK_LOCK = threading.Lock()
DEFAULT_TASK = (
    "Abre una pestaña nueva en https://2captcha.com/demo/rotatecaptcha, resuelve el "
    "captcha y comprueba el resultado del formulario."
)
# Las imágenes llegan al modelo mediante browser_screenshot, igual que en BrowserAgent.
# No necesita herramientas de archivos, credenciales, JS arbitrario ni una API de pago.
TOOL_NAMES = frozenset({
    "browser_open", "browser_snapshot", "browser_screenshot", "browser_click",
    "browser_fill", "browser_type", "browser_press", "browser_keyboard_type",
    "browser_keydown", "browser_keyup", "browser_hover", "browser_focus",
    "browser_check", "browser_select", "browser_scroll", "browser_scrollintoview",
    "browser_drag", "browser_get_text", "browser_get_html", "browser_get_attr",
    "browser_get_url", "browser_get_title", "browser_get_count", "browser_get_box",
    "browser_get_styles",
    "browser_is_visible", "browser_is_enabled", "browser_is_checked",
    "browser_wait_selector", "browser_wait_ms", "browser_wait_text", "browser_wait_load",
    "browser_tab_list", "browser_tab_new", "browser_tab_switch",
    "browser_frame_switch", "browser_mouse_move", "browser_mouse_down",
    "browser_mouse_up", "browser_mouse_wheel",
})


def captcha_settings(config) -> dict:
    """Valida configurable.captcha y devuelve enabled + allowed_domains normalizados."""
    configurable = (config or {}).get("configurable", {}) or {}
    raw = configurable.get(SETTINGS_KEY, {}) or {}
    if not isinstance(raw, dict):
        raise ValueError("configurable.captcha debe ser un objeto.")
    unknown = set(raw) - _SETTINGS
    if unknown:
        raise ValueError("Opciones desconocidas en configurable.captcha: " + ", ".join(sorted(map(str, unknown))))
    enabled = raw.get("enabled", True)
    if type(enabled) is not bool:
        raise ValueError("configurable.captcha.enabled debe ser true o false.")
    extra = raw.get("allowed_domains", [])
    if not isinstance(extra, (list, tuple)) or not all(isinstance(item, str) and item.strip() for item in extra):
        raise ValueError("configurable.captcha.allowed_domains debe ser una lista de dominios.")
    domains = []
    for item in (*DEFAULT_ALLOWED_DOMAINS, *extra):
        host = (urlsplit(item if "//" in item else f"//{item}").hostname or "").lower().lstrip(".")
        if host.startswith("www."):
            host = host[4:]
        if host and host not in domains:
            domains.append(host)
    return {"enabled": enabled, "allowed_domains": domains}


def domain_allowed(url: str | None, allowed: list[str]) -> bool:
    host = (urlsplit(url or "").hostname or "").lower()
    return bool(host) and any(host == domain or host.endswith("." + domain) for domain in allowed)


def _current_url(executor) -> str | None:
    try:
        outer = json.loads(executor.run(["get", "url"]))
        inner = json.loads(outer.get("stdout") or "{}") if outer.get("ok") else {}
        data = inner.get("data", inner) if isinstance(inner, dict) else {}
        return data.get("url") if isinstance(data, dict) else None
    except Exception:
        return None


def authorization_failure(url: str | None, settings: dict) -> str | None:
    """JSON __rpa_failure__ si el captcha de esta página no está autorizado; None si lo está."""
    if settings["enabled"] and domain_allowed(url, settings["allowed_domains"]):
        return None
    host = urlsplit(url or "").hostname or "desconocido"
    reason = ("La resolución de captchas está desactivada (configurable.captcha.enabled=false)."
              if not settings["enabled"] else
              f"El dominio {host} no está autorizado para resolver captchas.")
    return json.dumps({"__rpa_failure__": {
        "message": f"{reason} No se intenta resolver ni esquivar la comprobación de seguridad del sitio: "
                   "requiere que una persona la resuelva a mano.",
        "evidence": {"url": url, "code": "CAPTCHA_NOT_AUTHORIZED",
                     "allowed_domains": settings["allowed_domains"]},
    }}, ensure_ascii=False)


def build_captcha_agent(*, model, executor):
    """Construye un agente con modelo y sesión prestados, sin ejecutarlo."""
    tools = [item for item in executor.tools if item.name in TOOL_NAMES]
    return create_agent(
        model=model,
        tools=tools,
        system_prompt=SYSTEM_PROMPT,
        name="CaptchaSolverAgent",
        middleware=[AgentModelConfigMiddleware(AGENT_ID)],
    )


@lru_cache(maxsize=1)
def _default_runtime():
    # El CLI prepara la conexión y el modelo al ejecutar el primer encargo,
    # no al importar este módulo. La delegación usa el executor del padre.
    load_dotenv()
    os.environ.setdefault("AGENT_BROWSER_CDP", "9223")
    os.environ.setdefault("RPA_CHROME_AUTOLAUNCH", "1")
    executor = BrowserExecutor(
        session=os.environ.get("CAPTCHA_BROWSER_SESSION", "browser"),
        timeout=90,
        groups=["Core", "Get info", "Check state", "Wait", "Tabs & frames", "Mouse"],
    )
    return build_captcha_agent(
        model=default_openrouter_model(AGENT_ID), executor=executor,
    ), executor


def _invoke_task(task: str, config: RunnableConfig, runtime):
    """Ejecuta un encargo con recursos prestados sin bloquear las tools hijas."""
    if not task.strip():
        raise ValueError("La tarea del agente captcha_solver no puede estar vacía.")
    # No mantener executor.transaction() durante agent.invoke(): LangGraph
    # ejecuta las tools en otros hilos y bloquearía su RLock de sesión.
    with _TASK_LOCK:
        agent, _executor = runtime()
        result = agent.invoke(
            {"messages": [{"role": "user", "content": task}]}, config=config,
        )
    messages = result.get("messages", [])
    final = messages[-1] if messages else None
    if not isinstance(final, AIMessage) or final.tool_calls or not final.text.strip():
        raise ValueError("CaptchaSolverAgent no devolvió un resultado final de texto.")
    # LangChain también admite bloques de contenido; la herramienta debe
    # entregar texto para que el motor reconozca el JSON y __rpa_failure__.
    return str(final.text)


@tool("CaptchaSolverAgent")
def captcha_task(task: str, config: RunnableConfig):
    """Resuelve y verifica captchas en la web indicada o en la pestaña actual.

    Usa visión e interacción real para texto, preguntas, selección de imágenes,
    clics, rotaciones y puzles, incluidos widgets e iframes de sus proveedores.
    Conserva la página si el reto ya está abierto. Devuelve evidencia observada
    y distingue éxito, fallo, bloqueo y proveedor no disponible. No garantiza
    resolver cualquier reto ni utiliza la API de pago de 2Captcha.
    """
    if not captcha_settings(config)["enabled"]:
        return authorization_failure(None, captcha_settings(config))
    return _invoke_task(task, config, _default_runtime)


def build_captcha_delegate(*, executor, model=None):
    """Herramienta hija con la misma sesión del browser y modelo propio diferido."""
    @lru_cache(maxsize=1)
    def runtime():
        return build_captcha_agent(
            model=model if model is not None else default_openrouter_model(AGENT_ID),
            executor=executor,
        ), executor

    @tool("browser_solve_captcha")
    def delegate(task: str, config: RunnableConfig) -> str:
        """Delega el captcha observado en la pestaña actual a un especialista visual.

        Solo actúa en dominios autorizados (demos de prueba y configurable.captcha.
        allowed_domains); en otro dominio devuelve __rpa_failure__ con code
        CAPTCHA_NOT_AUTHORIZED sin tocar la página: informa del bloqueo, no lo
        esquives. Describe el reto, URL/pestaña e iframe observados y las acciones
        ya intentadas. Conserva la sesión sin recargar ni navegar.
        Llámala sola, sin otras tools en paralelo. Devuelve JSON con status y
        evidence, o __rpa_failure__. pending_verification indica que debes realizar
        el envío autorizado y comprobar la aceptación. Después vuelve a observar
        y continúa tu tarea; resolver el captcha no completa la tarea original.
        """
        if not task.strip():
            raise ValueError("La tarea del agente captcha_solver no puede estar vacía.")
        # Puerta determinista: la URL real de la pestaña, no lo que diga el modelo.
        denied = authorization_failure(_current_url(executor), captcha_settings(config))
        if denied is not None:
            return denied
        # La llamada exterior sigue siendo una tool de BrowserAgent. Solo el
        # grafo hijo cambia de identidad, conservando callbacks y contexto RPA.
        metadata = config.get("metadata", {})
        child_config = {
            **config,
            "run_name": "CaptchaSolverAgent",
            "metadata": {
                **metadata,
                "parent_agent_id": metadata.get("agent_id", "browser"),
                "agent_id": AGENT_ID,
                "agent_tool_name": "CaptchaSolverAgent",
            },
            "tags": [*config.get("tags", []), AGENT_ID],
        }
        instruction = (
            "DELEGACIÓN DE BROWSERAGENT: resuelve únicamente el captcha observado "
            "en la pestaña actual. Conserva la pestaña y la URL; no abras otra, "
            "no recargues ni navegues a una demo. Puedes interactuar con los "
            "iframes del proveedor y con las transiciones propias del reto. "
            "Antes de terminar vuelve al frame principal. No ejecutes el resto "
            "del trabajo de BrowserAgent ni envíes formularios de negocio. "
            "Devuelve JSON con url, captcha_type, status, attempts, evidence "
            "y remaining_work. Solo usa status=solved con evidencia observada "
            "de aceptación. Si ya rellenaste el captcha pero solo el envío del "
            "formulario de negocio permite validarlo, devuelve "
            "status=pending_verification con evidencia del campo completado y "
            "remaining_work indicando el envío y comprobación pendientes del "
            "padre. Ante un bloqueo real usa __rpa_failure__.\n\n"
            f"CONTEXTO DEL RETO:\n{task}"
        )
        result = _invoke_task(instruction, child_config, runtime)
        try:
            value = json.loads(result)
        except (ValueError, TypeError):
            value = None
        if isinstance(value, dict):
            if "__rpa_failure__" in value:
                return result
            if value.get("status") == "solved" and value.get("evidence"):
                return result
            if (value.get("status") == "pending_verification"
                    and value.get("evidence") and value.get("remaining_work")):
                return result
        # Una respuesta textual o un reto bloqueado no se presenta al padre
        # como una operación completada. El padre conserva su contrato final.
        return json.dumps({"__rpa_failure__": {
            "message": "El captcha no se ha resuelto con evidencia de aceptación.",
            "evidence": value if isinstance(value, dict) else {},
        }}, ensure_ascii=False)

    return delegate


def main():
    parser = argparse.ArgumentParser(description=captcha_task.description)
    parser.add_argument("task", nargs="?", default=DEFAULT_TASK)
    parser.add_argument("--model", help="Modelo OpenRouter con visión y herramientas")
    parser.add_argument("--recursion-limit", type=int, default=160)
    args = parser.parse_args()
    if args.recursion_limit < 1:
        parser.error("--recursion-limit debe ser positivo")

    from services.logger import AgentLogger

    logger = AgentLogger()
    config = {
        "callbacks": [logger], "run_name": "CaptchaSolverAgent",
        "tags": [AGENT_ID, "browser", "automation"],
        "metadata": {"agent_id": AGENT_ID},
        "recursion_limit": args.recursion_limit,
        "configurable": {"models": {AGENT_ID: {"model": args.model}}} if args.model else {},
    }
    try:
        print(captcha_task.invoke({"task": args.task}, config=config))
    finally:
        print(logger.format_summary())
        logger.close()


if __name__ == "__main__":
    main()
