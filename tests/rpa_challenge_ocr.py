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
from orchestration.recon import planner_request, print_recon_summary, resolve_recon_settings, run_recon
from services.logger import AgentLogger
from services.planner_validation import PlannerValidationError
from services.workflow_visualizer import visualize_workflow
from agents.BrowserAgent import  browser_task
from agents.ExcelAgent import excel_task
from agents.SystemAgent import system_task, close_system_runtimes
from agents.DocumentAgent import document_task, close_document_runtimes
from agents.ScraperAgent import scraper_task, close_scraper_runtimes
from agents.DesktopAgent import desktop_task, close_desktop_runtimes
from agents.ConsoleAgent import console_task, close_console_runtimes
from agents.MailAgent import mail_task, close_mail_runtimes
from agents.CloudAgent import cloud_task, close_cloud_runtimes
from agents.MessagingAgent import messaging_task, close_messaging_runtimes
from agents.CaptchaSolverAgent import captcha_settings
from agents.TransformAgent import transform_agent
from agents.DatabaseAgent import database_task, close_database_runtimes
from toolset.browser.tab_cleanup import RunTabTracker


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
    # Captchas solo en dominios autorizados (demos + configurable.captcha.allowed_domains).
    captcha_settings(config)
    browser_settings["captcha"] = deepcopy(configurable.get("captcha", {}))
    return {
        "browser": ToolAgent(
            browser_task,
            argument="task",
            configurable=browser_settings,
        ),
        "excel": ToolAgent(excel_task, argument="task", configurable=shared),
        "system": ToolAgent(system_task, argument="task", configurable={
            **shared, "system": deepcopy(configurable.get("system", {})),
        }),
        "document": ToolAgent(document_task, argument="task", configurable={
            **shared, "document": deepcopy(configurable.get("document", {})),
        }),
        # Scraping masivo por recetas: el LLM aprende selectores; el código extrae.
        "scraper": ToolAgent(scraper_task, argument="task", configurable={
            **shared, "scraper": deepcopy(configurable.get("scraper", {})),
        }),
        # Apps nativas y diálogos del sistema por accesibilidad (agent-desktop).
        "desktop": ToolAgent(desktop_task, argument="task", configurable={
            **shared, "desktop": deepcopy(configurable.get("desktop", {})),
        }),
        # Robot Console: colas e items, assets, logs y estado de la ejecución.
        "console": ToolAgent(console_task, argument="task", configurable={
            **shared, "console": deepcopy(configurable.get("console", {})),
        }),
        # Correo IMAP/SMTP: leer, buscar, adjuntos, enviar y responder (credenciales en .env).
        "mail": ToolAgent(mail_task, argument="task", configurable={
            **shared, "mail": deepcopy(configurable.get("mail", {})),
        }),
        # Archivos remotos: Google Drive, OneDrive/SharePoint, SFTP, FTP (credenciales en .env).
        "cloud": ToolAgent(cloud_task, argument="task", configurable={
            **shared, "cloud": deepcopy(configurable.get("cloud", {})),
        }),
        # Mensajería: Telegram, Slack, Teams y WhatsApp (credenciales en .env).
        "messaging": ToolAgent(messaging_task, argument="task", configurable={
            **shared, "messaging": deepcopy(configurable.get("messaging", {})),
        }),
        # Pasos mecánicos sin modelo: normalizar, reunir resultados, escribir/validar archivos.
        # Bases de datos SQL con modelo: explorar el esquema y redactar consultas.
        "database": ToolAgent(database_task, argument="task", configurable={
            **shared, "database": deepcopy(configurable.get("database", {})),
        }),
        # Pasos mecánicos sin modelo: normalizar, tablas pandas, SQL conocido, Word/PDF, archivos.
        "transform": transform_agent(
            database=deepcopy(configurable.get("database", {})),
            reports=deepcopy(configurable.get("reports", {})),
            system=deepcopy(configurable.get("system", {})),
        ),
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
    unknown = set(settings) - {"transaction_max_retries", "task_max_retries"}
    if unknown:
        raise ValueError("Opciones desconocidas en config.configurable.execution: "
                         + ", ".join(sorted(map(str, unknown))))
    retries = settings.get("transaction_max_retries")
    if retries is not None and (type(retries) is not int or retries < 0):
        raise ValueError("config.configurable.execution.transaction_max_retries "
                         "debe ser un entero mayor o igual que 0, o None.")
    task_retries = settings.get("task_max_retries", 1)
    if type(task_retries) is not int or task_retries < 0:
        raise ValueError("config.configurable.execution.task_max_retries "
                         "debe ser un entero mayor o igual que 0.")
    return {"transaction_max_retries": retries, "task_max_retries": task_retries}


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
    request = """navega a https://rpachallengeocr.azurewebsites.net/  en modo headless y completa la tarea que se indica.
                Obten una prueba (captura de pantalla) de que lo has completado correctamente y déjala en el escritorio.
                Indica el tiempo que te ha llevado completarla
            """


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
            # Reconocimiento previo al planner: observa sin cambiar estado.
            "recon": {
                # "assume": registra supuestos · "ask": pregunta por consola.
                "questions": "assume",
                # Acciones concedidas de antemano: login, unknown,
                # external_navigation, dialog_accept. El resto se pide por consola.
                "permissions": [],
                "max_tool_calls": 40,
                "max_seconds": 300,
            },
            "planner": {
                "max_validation_retries": 4, "max_fresh_attempts": 2,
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

    # Pestañas abiertas antes de la ejecución: no se tocan al limpiar.
    browser_tabs = RunTabTracker().start()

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
        resolve_recon_settings(config)
        recon = run_recon(request, config, directory=execution_directory)
        print_recon_summary(recon)

        result = planner.invoke(
            {
                "messages": [
                    *messages,
                    HumanMessage(content=planner_request(request, recon.dossier)),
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
            try:
                close_system_runtimes()
            finally:
                try:
                    try:
                        close_document_runtimes()
                    finally:
                        close_scraper_runtimes()
                        close_desktop_runtimes()
                        close_console_runtimes()
                        close_mail_runtimes()
                        close_cloud_runtimes()
                        close_messaging_runtimes()
                        close_database_runtimes()
                finally:
                    try:
                        tabs = browser_tabs.close()
                        if tabs["closed"] or tabs["errors"]:
                            print(f"Pestañas del navegador cerradas: {len(tabs['closed'])}"
                                  + (f" (errores: {tabs['errors']})" if tabs["errors"] else ""))
                    finally:
                        agent_logger.close()


if __name__ == "__main__":
    import sys

    outcome = main()
    if isinstance(outcome, dict) and outcome.get("status") in {"failed", "blocked", "aborted"}:
        # Aviso final visible (tras el resumen de costes) y código de salida de error.
        status, stage, run_id = outcome["status"], outcome.get("stage", "execution"), outcome.get("run_id")
        print(f"\n❌ EJECUCIÓN FALLIDA · fase: {'planificación' if stage == 'planning' else stage}"
              f" · estado: {status} · run: {run_id}", file=sys.stderr)
        sys.exit(1)
