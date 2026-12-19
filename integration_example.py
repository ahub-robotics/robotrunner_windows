"""Punto de entrada para conectar tus agentes y el Plan que ya genera tu planner.

Este módulo no construye modelos de pago ni importa rutas inventadas de tu app.
Pasa los agentes que ya tienes creados, sin el callback anterior.

    registro = crear_registro(browser_agent, excel_agent)
    Plan = build_plan_model(registro)
    plan = Plan.model_validate_json(texto_json_del_planner)
    estado = ejecutar_plan(plan, registro, directory="runs/mi_proceso")

Si tu Plan ya está validado, puedes conservar tu registro del planner y pasar
directamente un mapping de adaptadores a ejecutar_plan.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable

from pydantic import BaseModel

from models.Plan import build_plan_model
from orchestration.executor import (
    AgentCall,
    AgentRegistry,
    DebugConsole,
    LangChainAgent,
    WorkflowExecutor,
)
from orchestration.executor.agents import AgentAdapter


def crear_registro(browser_agent: Any, excel_agent: Any) -> AgentRegistry:
    """Los IDs deben coincidir con los valores de agent del Plan."""
    registro = AgentRegistry()
    registro.register(
        "browser",
        LangChainAgent(browser_agent),
        "Ejecuta las tareas del navegador.",
    )
    registro.register(
        "excel",
        LangChainAgent(excel_agent),
        "Ejecuta las tareas de Excel.",
    )
    return registro


def ejecutar_plan(
    plan: BaseModel,
    agents: AgentRegistry | Mapping[str, AgentAdapter],
    *,
    directory: str | Path = "runs/mi_proceso",
    interactive: bool = True,
    validators: Mapping[str, Callable[[AgentCall, Any], None]] | None = None,
) -> dict[str, Any]:
    """Abrir una ejecución y continuar de forma interactiva o hasta una pausa.

    interactive=False devuelve el estado en una espera, error o finalización.
    Para integrar un servidor de eventos que mantenga abierto el ejecutor,
    utiliza directamente el context manager WorkflowExecutor.
    """
    with WorkflowExecutor(
        plan, agents, directory=directory, validators=validators
    ) as executor:
        if interactive:
            DebugConsole(executor).cmdloop()
        else:
            executor.run()
        return executor.inspect()


def validar_confirmacion(call: AgentCall, result: Any) -> None:
    """Ejemplo opcional para wait_confirmation del plan de inventario.

    La correlación de order_id/sku ya la comprueba el buzón. Este validador
    añade el requisito de negocio: el proveedor confirmó el pedido.
    """
    if result.get("status") != "confirmed":
        raise ValueError(
            f"{call.task_id}: el proveedor no ha confirmado el pedido."
        )
