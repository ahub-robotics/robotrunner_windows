import json
import textwrap
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from langchain_core.messages import HumanMessage

from agents.utils.model_config import validate_agent_models
from agents.utils.browser_progress import resolve_browser_progress_settings
from agents.utils.collection_progress import resolve_collection_progress_settings
from orchestration.executor import DebugConsole, ToolAgent, WorkflowExecutor
from orchestration.executor.entry import crear_registro
from orchestration.executor.logging import preview
from orchestration.planner import Plan, messages, planner
from services.logger import AgentLogger
from services.planner_validation import PlannerValidationError
from services.workflow_visualizer import visualize_workflow
from agents.BrowserAgent import  browser_task
from agents.ExcelAgent import excel_task


def crear_agentes(config=None):
    """Propagar modelos por agente conservando callbacks y contexto del motor."""
    validate_agent_models(config)
    progress_settings = resolve_browser_progress_settings(config)
    collection_settings = resolve_collection_progress_settings(config)
    configurable = (config or {}).get("configurable", {})
    shared = {"models": deepcopy(configurable.get("models", {}))}
    browser_settings = deepcopy(shared)
    browser_settings["browser_progress"] = progress_settings
    browser_settings["browser_collection"] = collection_settings
    if "browser_model" in configurable:
        browser_settings["browser_model"] = deepcopy(configurable["browser_model"])
    return {
        "browser": ToolAgent(
            browser_task,
            argument="task",
            configurable=browser_settings,
        ),
        "excel": ToolAgent(excel_task, argument="task", configurable=shared),
    }


AGENTES = crear_agentes()


def resolve_execution_settings(config=None):
    """Validar la política del motor antes de invocar al planificador."""
    if config is None:
        config = {}
    if not isinstance(config, Mapping):
        raise ValueError("config debe ser un objeto.")
    configurable = config.get("configurable", {})
    if not isinstance(configurable, Mapping):
        raise ValueError("config.configurable debe ser un objeto.")
    settings = configurable.get("execution", {})
    if not isinstance(settings, Mapping):
        raise ValueError("config.configurable.execution debe ser un objeto.")
    unknown = set(settings) - {"transaction_max_retries"}
    if unknown:
        raise ValueError("Opciones desconocidas en config.configurable.execution: "
                         + ", ".join(sorted(map(str, unknown))))
    retries = settings.get("transaction_max_retries")
    if retries is not None and (type(retries) is not int or retries < 0):
        raise ValueError("config.configurable.execution.transaction_max_retries "
                         "debe ser un entero mayor o igual que 0, o None.")
    return {"transaction_max_retries": retries}


def _print_plan_tasks(tasks, depth=0):
    """Mostrar el recorrido sin volcar instrucciones ni esquemas JSON completos."""
    for task in tasks:
        owner = task.get("agent") or task["kind"]
        print(f"{'  ' * depth}- {preview(task['title'], 140)} [{owner}] · {task['id']}")
        if task["kind"] == "loop":
            print(f"{'  ' * (depth + 1)}Adquisición:")
            _print_plan_tasks(task.get("get_transactions", []), depth + 2)
            print(f"{'  ' * (depth + 1)}Por cada {task['item_name']}:")
            _print_plan_tasks(task["body"], depth + 2)
        elif task["kind"] == "conditional":
            for case in task["cases"]:
                print(f"{'  ' * (depth + 1)}Caso {case['value']}:")
                _print_plan_tasks(case["tasks"], depth + 2)
            if task.get("default_case"):
                print(f"{'  ' * (depth + 1)}Por defecto:")
                _print_plan_tasks(task["default_case"]["tasks"], depth + 2)


def _print_execution_error(error):
    print(f"\nERROR · {preview(error.get('type', 'Error'), 100)}")
    if error.get("task_path"):
        print(f"  Tarea: {error['task_path']}")
    if error.get("agent_id"):
        print(f"  Agente: {error['agent_id']} · Intento: {error.get('attempt', 1)}")
    print(textwrap.fill(preview(error.get("message", error), 4000), width=110,
                        initial_indent="  ", subsequent_indent="  "))


def _result_summary(value):
    if isinstance(value, list):
        return f"{len(value)} elementos"
    if isinstance(value, dict) and "processed_count" in value and "failed_count" in value:
        return f"{value['processed_count']} procesados · {value['failed_count']} fallidos"
    return preview(value, 300)


def main():
    # ---------------------------------------------------------
    # 1. DEFINIR LA TAREA
    # ---------------------------------------------------------
    request = (
        "Go to https://rpachallenge.com/, donwload the input file, "
        "for each line in the spreadsheet "
        "input data into the form ans sumbit"

    )

    # ---------------------------------------------------------
    # 2. CONFIGURAR LOS MODELOS DE TODOS LOS AGENTES
    # ---------------------------------------------------------
    # Planner y especialistas comparten identificador y contabilidad por ejecución.
    execution_run_id = uuid4().hex
    execution_directory = Path("runs") / execution_run_id
    agent_logger = AgentLogger(
        jsonl_path=execution_directory.resolve() / "cost.jsonl",
        workflow_run_id=execution_run_id,
    )

    config = {
        "callbacks": [agent_logger],
        "run_name": "PlannerAgent",
        "tags": ["planner", "rpa"],
        "recursion_limit": 10,  # Límite del planner, independiente del navegador.
        "metadata": {
            "run_id": execution_run_id,
            "agent_id": "planner",
            "task_id": "planner",
            "task_path": "planner",
        },
        "configurable": {
            "execution": {
                # N reintentos adicionales permiten N+1 intentos de la tarea fallida.
                # 0 descarta la transacción al primer fallo; None detiene para gestión manual.
                "transaction_max_retries": 2,
            },
            # Límites por encargo del navegador, independientes de HTTP y del modelo.
            "browser_progress": {
                # Cupo compartido por todos los filtros de una misma tarea.
                "max_manual_adjustments": 24,
                "max_stagnant_adjustments": 3,
            },
            # Recuperación de la recogida de URLs, independiente de los sliders.
            "browser_collection": {
                "max_stagnant_rounds": 3,
                "max_actions_without_progress": 18,
                "max_recovery_actions": 6,
            },
            "planner": {
                "max_validation_retries": 2,
                "diagnostics_path": str((execution_directory / "planner_attempts.jsonl").resolve()),
            },
            # Identificadores de OpenRouter. Cada agente puede usar uno distinto.
            # Los modelos deben admitir herramientas; browser necesita visión
            # para interpretar las capturas que recibe como imágenes.
            "models": {
                "planner": {
                    "model": "openai/gpt-6-luna",
                    "temperature": 0.0,
                    "timeout_seconds": 120,
                    "max_retries": 2,
                    "retry_backoff_seconds": 1,
                },
                "browser": {
                    "model": "openai/gpt-6-luna",
                    "temperature": 0.6,
                    "parallel_tool_calls": False,
                    # Tiempo de lectura HTTP por intento, independiente de Vercel.
                    "timeout_seconds": 120,
                    # Reintentos adicionales: 2 significa hasta 3 intentos HTTP.
                    "max_retries": 2,
                    "retry_backoff_seconds": 1,
                    # Solo estas capturas recientes se envían como imágenes.
                    "max_screenshots": 2,
                },
                "excel": {
                    "model": "openai/gpt-6-luna",
                    "temperature": 0.8,
                    "timeout_seconds": 120,
                    "max_retries": 2,
                    "retry_backoff_seconds": 1,
                },
            },
        },
    }

    try:
        execution_settings = resolve_execution_settings(config)
        model_settings = validate_agent_models(config)
        retries = execution_settings["transaction_max_retries"]
        policy = ("detener ante un fallo; recuperación manual" if retries is None else
                  f"{retries} reintentos adicionales · máximo {retries + 1} intentos por tarea fallida")
        print(f"\nTRANSACCIONES · {policy}")
        print("\nMODELOS POR AGENTE")
        for agent_id, settings in model_settings.items():
            parallel = (f" · llamadas paralelas={settings['parallel_tool_calls']}"
                        if "parallel_tool_calls" in settings else "")
            transport = (f" · timeout HTTP={settings['timeout_seconds']:g} s"
                         f" · máximo {settings['max_retries'] + 1} intentos HTTP")
            images = (f" · capturas recientes={settings['max_screenshots']}"
                      if "max_screenshots" in settings else "")
            print(f"  {agent_id}: {settings['model']} · temperatura={settings['temperature']:g}{parallel}{transport}{images}")
        # -----------------------------------------------------
        # 3. PEDIR EL PLAN
        # -----------------------------------------------------
        result = planner.invoke(
            {
                "messages": [
                    *messages,
                    HumanMessage(content=request),
                ]
            },
            config=config,
        )

        plan = result.get("structured_response")

        if plan is None:
            raise RuntimeError(
                "El planner no devolvió una respuesta estructurada."
            )

        # -----------------------------------------------------
        # 4. VISUALIZAR Y MOSTRAR EL PLAN
        # -----------------------------------------------------
        Path("outputs").mkdir(parents=True, exist_ok=True)

        visualize_workflow(
            plan,
            output_path="outputs/workflow.html",
        )

        print("\nPLAN GENERADO")
        print(textwrap.fill(preview(plan.objective, 1000), width=110))
        _print_plan_tasks(plan.model_dump(mode="json")["tasks"])
        for blocker in plan.blockers:
            print(f"  Bloqueo: {preview(blocker, 500)}")

        # -----------------------------------------------------
        # 5. CONECTAR LOS AGENTES REALES
        # -----------------------------------------------------
        # Cada adaptador recibe models. El motor añade la contabilidad
        # compartida y conserva el contexto y los límites de cada tarea.
        execution_registry = crear_registro(crear_agentes(config))

        # -----------------------------------------------------
        # 6. EJECUTAR EL PLAN
        # -----------------------------------------------------
        with WorkflowExecutor(
            plan=plan,
            agents=execution_registry,
            directory=execution_directory,
            run_id=execution_run_id,
            callbacks=[agent_logger],
            **execution_settings,
        ) as executor:

            print("\nINICIANDO EJECUCIÓN")
            print(f"Carpeta: {execution_directory.resolve()}")
            print("Seguimiento: execution.log · Detalle: events.jsonl · Costes: cost.jsonl · Plan: plan.json")

            # Empieza a ejecutar inmediatamente.
            # Continúa hasta finalizar, fallar o alcanzar una espera.
            state = executor.run()

            # -------------------------------------------------
            # 7. ABRIR LA CONSOLA SI NECESITA INTERVENCIÓN
            # -------------------------------------------------
            if state["status"] in {"waiting", "failed", "blocked"}:
                print(f"\nEjecución detenida: {state['status']}")

                if state.get("wait"):
                    print("\nESPERA PENDIENTE")
                    print(
                        json.dumps(
                            state["wait"],
                            ensure_ascii=False,
                            indent=2,
                        )
                    )

                if state.get("error"):
                    _print_execution_error(state["error"])

                # Permite inspeccionar, responder, publicar eventos,
                # reintentar y continuar utilizando el mismo ejecutor.
                DebugConsole(executor).cmdloop()

                state = executor.inspect()

            # -------------------------------------------------
            # 8. MOSTRAR EL RESULTADO FINAL
            # -------------------------------------------------
            print("\nRESULTADO DE LA EJECUCIÓN")
            print(f"Estado: {state['status']}")
            print(f"Run ID: {state['run_id']}")

            for task_id, output in state["outputs"].items():
                print(textwrap.fill(f"{task_id}: {_result_summary(output)}", width=110,
                                    initial_indent="  ", subsequent_indent="    "))
            print(f"Registro: {executor.log.log_path.resolve()}")

            return state

    except PlannerValidationError as exc:
        error = exc.to_error()
        print("\nPLANIFICACIÓN NO RESUELTA")
        _print_execution_error(error)
        print(f"Diagnóstico: {exc.diagnostics_path}")
        return {
            "status": "failed", "stage": "planning", "run_id": execution_run_id,
            "error": error, "outputs": {},
        }
    finally:
        try:
            print("\nRESUMEN COMPLETO: PLANNER Y ESPECIALISTAS")
            print(agent_logger.format_summary())
            print(f"Contabilidad: {(execution_directory / 'cost.jsonl').resolve()}")
        finally:
            agent_logger.close()


if __name__ == "__main__":
    main()
