"""Entrada genérica: un plan, un registro y una configuración de ejecución.

Este módulo no conoce objetivos de negocio ni identifica tareas concretas.
Admite el AGENTES de herramientas del proyecto o un AgentRegistry preparado.
"""

from __future__ import annotations

import argparse
import importlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable

from langchain_core.tools import BaseTool
from pydantic import BaseModel

from models.Plan import build_plan_model
from .agents import AgentCall, AgentRegistry, FunctionAgent, LangChainAgent, ToolAgent
from .console import DebugConsole
from .engine import WorkflowExecutor


def crear_registro(agentes: AgentRegistry | Mapping[str, Any]) -> AgentRegistry:
    """Conservar los IDs y adaptar las herramientas que reciben tarea: str.

    Para otras firmas, registra un ToolAgent con argument personalizado,
    LangChainAgent con su entrada/salida, o FunctionAgent. No se invoca aquí
    ninguna herramienta ni se construyen modelos de lenguaje.
    """
    if isinstance(agentes, AgentRegistry):
        return agentes
    if not isinstance(agentes, Mapping):
        raise TypeError("agentes debe ser un mapping o un AgentRegistry.")
    registro = AgentRegistry()
    for agent_id, component in agentes.items():
        if isinstance(component, BaseTool):
            schema = component.get_input_schema().model_json_schema()
            missing = set(schema.get("required", [])) - {"tarea"}
            if "tarea" not in schema.get("properties", {}) or missing:
                raise TypeError(
                    f"{agent_id!r}: el adaptador automático espera una herramienta "
                    "con tarea: str y sin otros argumentos obligatorios. "
                    "Pasa ToolAgent(herramienta, argument='nombre_real') para un "
                    "argumento distinto, o un adaptador con input_builder propio."
                )
            adapter = ToolAgent(component, argument="tarea")
            description = component.description
        elif isinstance(component, (LangChainAgent, FunctionAgent)):
            adapter = component
            description = getattr(
                getattr(component, "runnable", None), "description", None
            ) or f"Agente registrado: {agent_id}."
        else:
            raise TypeError(
                f"{agent_id!r}: adapta explícitamente el objeto. Usa LangChainAgent "
                "para un agente que recibe messages, ToolAgent para una herramienta "
                "o FunctionAgent para una función (call, config)."
            )
        registro.register(agent_id, adapter, description)
    return registro


def validar_plan(
    plan: BaseModel | Mapping[str, Any] | str,
    registro: AgentRegistry,
) -> BaseModel:
    """Validar cualquier plan del esquema frente al catálogo actual."""
    Plan = build_plan_model(registro)
    if isinstance(plan, BaseModel):
        plan = plan.model_dump(mode="json")
    if isinstance(plan, str):
        return Plan.model_validate_json(plan)
    if isinstance(plan, Mapping):
        return Plan.model_validate(dict(plan))
    raise TypeError("plan debe ser un modelo Pydantic, un diccionario o texto JSON.")


def ejecutar_plan(
    plan: BaseModel | Mapping[str, Any] | str,
    agentes: AgentRegistry | Mapping[str, Any],
    *,
    directory: str | Path | None = None,
    interactive: bool = True,
    validators: Mapping[str, Callable[[AgentCall, Any], None]] | None = None,
    max_attempts: int = 3,
    transaction_max_retries: int | None = None,
) -> dict[str, Any]:
    """Ejecutar el plan recibido; el comportamiento de negocio reside en él."""
    registro = crear_registro(agentes)
    plan_validado = validar_plan(plan, registro)
    with WorkflowExecutor(
        plan_validado,
        registro,
        directory=directory,
        validators=validators,
        max_attempts=max_attempts,
        transaction_max_retries=transaction_max_retries,
    ) as executor:
        if interactive:
            DebugConsole(executor).cmdloop()
        else:
            executor.run()
        return executor.inspect()


def _cargar_agentes(reference: str) -> AgentRegistry | Mapping[str, Any]:
    """Importar el registro existente por modulo:variable, sin inventar rutas."""
    module_name, separator, attribute = reference.partition(":")
    if not separator or not module_name or not attribute or ":" in attribute:
        raise ValueError("--agentes necesita el formato modulo:AGENTES.")
    module = importlib.import_module(module_name)
    value = getattr(module, attribute)
    if not isinstance(value, (AgentRegistry, Mapping)):
        raise TypeError(
            f"{reference!r} debe señalar un mapping o un AgentRegistry ya creado."
        )
    return value


def main(
    agentes: AgentRegistry | Mapping[str, Any] | None = None,
    plan: BaseModel | Mapping[str, Any] | str | None = None,
    *,
    argv: list[str] | None = None,
) -> int:
    """CLI reutilizable; también recibe directamente los objetos del proyecto."""
    parser = argparse.ArgumentParser(
        description="Ejecutar cualquier Plan válido con los agentes registrados."
    )
    parser.add_argument(
        "--plan", type=Path,
        help="Archivo JSON del plan. Se omite si pasas plan= desde Python.",
    )
    parser.add_argument(
        "--agentes",
        help="Registro existente en formato modulo:AGENTES. Se omite al pasarlo desde Python.",
    )
    parser.add_argument(
        "--directory", type=Path,
        help="Carpeta de ejecución; reutilizarla reanuda el mismo plan.",
    )
    parser.add_argument(
        "--run", action="store_true",
        help="Ejecutar hasta fin, error o espera sin abrir la consola.",
    )
    parser.add_argument(
        "--validate-only", action="store_true",
        help="Validar plan y agentes sin ejecutar tareas.",
    )
    parser.add_argument("--max-attempts", type=int, default=3,
                        help="Máximo de intentos para la recuperación manual (predeterminado: 3).")
    parser.add_argument(
        "--transaction-max-retries", type=int, default=None,
        help="Reintentos adicionales de la tarea fallida dentro de una transacción; "
             "N permite N+1 intentos, 0 descarta al primer fallo. Omitir detiene para gestión manual.",
    )
    args = parser.parse_args(argv)
    if args.max_attempts < 1:
        parser.error("--max-attempts debe ser positivo.")
    if args.transaction_max_retries is not None and args.transaction_max_retries < 0:
        parser.error("--transaction-max-retries debe ser mayor o igual que cero.")

    if agentes is None:
        if not args.agentes:
            parser.error("Pasa agentes=AGENTES desde Python o indica --agentes modulo:AGENTES.")
        agentes = _cargar_agentes(args.agentes)
    elif args.agentes:
        parser.error("Elige agentes= desde Python o --agentes; se han recibido los dos.")

    if plan is None:
        if args.plan is None:
            parser.error("Pasa plan= desde Python o indica --plan archivo.json.")
        plan = args.plan.read_text(encoding="utf-8")
    elif args.plan is not None:
        parser.error("Elige plan= desde Python o --plan; se han recibido los dos.")
    registro = crear_registro(agentes)
    plan_validado = validar_plan(plan, registro)
    print("Agentes registrados:", ", ".join(
        entry["agent_id"] for entry in registro.get_catalog()
    ))
    print("Objetivo:", plan_validado.objective)
    print("Reintentos adicionales por transacción:",
          "desactivados (gestión manual)" if args.transaction_max_retries is None else args.transaction_max_retries)
    if args.validate_only:
        print("Plan válido. No se han ejecutado tareas.")
        if plan_validado.blockers:
            print("Bloqueos del plan:", "; ".join(plan_validado.blockers))
        return 0

    estado = ejecutar_plan(
        plan_validado, registro, directory=args.directory,
        interactive=not args.run, max_attempts=args.max_attempts,
        transaction_max_retries=args.transaction_max_retries,
    )
    print(json.dumps({
        "run_id": estado["run_id"],
        "status": estado["status"],
        "outputs": estado["outputs"],
        "wait": estado["wait"],
        "error": estado["error"],
    }, ensure_ascii=False, indent=2, allow_nan=False))
    return 1 if estado["status"] in {"failed", "aborted"} else 0


if __name__ == "__main__":
    raise SystemExit(main())
