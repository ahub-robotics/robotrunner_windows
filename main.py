import json
import os
import sys
import textwrap
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from toolset.console.launch import load_robot_env, parse_launch_argument

# Lanzado por Robot Runner: los agentes crean sus modelos al importarse y necesitan ya las
# claves, así que los secretos de la máquina se cargan antes de importar nada más.
if len(sys.argv) > 1 and parse_launch_argument(sys.argv[1]) is not None:
    load_robot_env()

from langchain_core.messages import HumanMessage

from agents.utils.model_config import validate_agent_models
from agents.utils.browser_progress import resolve_browser_progress_settings
from agents.utils.collection_progress import resolve_collection_progress_settings
from orchestration.executor import DebugConsole, ToolAgent, WorkflowExecutor
from orchestration.executor.entry import crear_registro
from orchestration.executor.human import HumanGateway
from orchestration.executor.logging import preview
from orchestration.planner import Plan, messages, planner
from orchestration.recipes import RecipeStore, resolve_recipe_settings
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
from toolset.console import apply_launch_arguments, launch_request, resolve_launch_request
from toolset.console.live_log import ConsoleEventHandler, ConsoleLogStream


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


def build_config(execution_run_id, execution_directory, agent_logger):
    """Configuración de una ejecución (la usan main() y la interfaz web)."""
    return {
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
            # Reconocimiento previo al planner (ReconAgent): observa webs y archivos de la
            # petición sin cambiar estado y entrega un dossier de hechos al planificador.
            "recon": {
                "enabled": True,
                # "assume": registra supuestos · "ask": pregunta por consola.
                "questions": "assume",
                # Acciones concedidas de antemano: login, unknown, external_navigation,
                # dialog_accept. Enviar, iniciar procesos, comprar o borrar nunca se conceden.
                "permissions": [],
                "max_tool_calls": 40,
                "max_seconds": 300,
            },
            # Captchas (CaptchaSolverAgent vía browser): solo en las demos de prueba y en los
            # dominios que añadas aquí porque el captcha es parte legítima de tu proceso.
            # En cualquier otro sitio un captcha se informa como bloqueo, sin intentar esquivarlo.
            "captcha": {"enabled": True, "allowed_domains": ["coches.net"]},
            # Correo (MailAgent): cuenta en .env (MAIL_ADDRESS, MAIL_PASSWORD, MAIL_IMAP_HOST,
            # MAIL_SMTP_HOST...). allowed_recipients amplía a quién puede escribir el robot.
            "mail": {"recipient_policy": "task", "allowed_recipients": [], "dry_run": False},
            # Archivos remotos (CloudAgent): remotos por defecto desde .env (CLOUD_SFTP_*, CLOUD_FTP_*,
            # GDRIVE_*, MS_*). remotes añade otros con nombre ({"nas": {"type": "sftp", "env_prefix": "NAS"}}).
            # allow_delete=True permite borrar rutas que el encargo no nombra (no recomendado).
            "cloud": {"remotes": {}, "allow_delete": False},
            # Mensajería (MessagingAgent): Telegram, Slack, Teams, WhatsApp en .env. Escribe solo al destino
            # por defecto de cada proveedor, a los del encargo o a allowed_destinations.
            "messaging": {"destination_policy": "task", "allowed_destinations": [], "dry_run": False},
            # Bases de datos (agente database y op sql_query/sql_execute de transform). Las URLs van
            # en .env (DB_VENTAS_URL=postgresql+psycopg://...) y aquí solo por referencia.
            # allow_write=True permite escribir sin que cada operación lo declare (no recomendado).
            "database": {"connections": {}, "allow_write": False, "max_rows": 10000, "timeout": 60},
            # Informes Word/PDF: de .docx a PDF con LibreOffice si está instalado ("auto")
            # o con Microsoft Word ("word"). Las plantillas HTML generan PDF sin programas externos.
            "reports": {"docx_pdf_converter": "auto"},
            # Validación humana (HumanTask): el robot pide una aprobación o un dato y espera.
            # Canal: correo al assignee si es una dirección; si no, default_channel
            # ("mail" con default_assignee, "robot_console" o "terminal" = consola de depuración).
            "human": {
                "default_channel": "terminal",
                "poll_seconds": 20,
                # Espera máxima de una validación sin plazo antes de devolver el control.
                "max_wait_seconds": 24 * 3600,
                "robot_console": {"robot_id": None, "queue_name": "Validaciones humanas"},
            },
            # Recetas: el plan de una ejecución que terminó bien se guarda en .rpa/recipes y
            # la misma petición se ejecuta después sin reconocimiento ni planificador. Si el
            # catálogo cambia y el plan ya no valida, o falla max_failures veces seguidas, se
            # retira y se planifica desde cero.
            "recipes": {"enabled": True, "max_failures": 2},
            "planner": {
                "max_validation_retries": 6, "max_fresh_attempts": 2,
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
                "system": {
                    "model": "openai/gpt-6-luna",
                    "temperature": 0.0,
                    "parallel_tool_calls": False,
                    "timeout_seconds": 120,
                    "max_retries": 2,
                    "retry_backoff_seconds": 1,
                },
                "document": {
                    "model": "openai/gpt-6-luna",
                    "temperature": 0.0,
                    "parallel_tool_calls": False,
                    "timeout_seconds": 120,
                    "max_retries": 2,
                    "retry_backoff_seconds": 1,
                },
            },
        },
    }



def _launched_by_console():
    return len(sys.argv) > 1 and parse_launch_argument(sys.argv[1]) is not None


def _prepare_unattended():
    """Arranque desde Robot Runner: carpeta del robot, salida UTF-8 y secretos de la máquina."""
    # El runner lanza main.py desde su propia carpeta: runs/, outputs/ y .rpa/ van junto al robot.
    os.chdir(Path(__file__).resolve().parent)
    # En Windows la tubería usa cp1252 y los acentos o emojis tumbarían el print.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    env_file = load_robot_env()
    print(f"Robot Console · secretos de la máquina: {env_file or 'no hay archivo (RPA_ENV_FILE o ~/Robot/rpa-agent.env)'}")


#: Logs en vivo hacia Robot Console (solo cuando la consola lanzó el robot).
_LIVE_LOG = None


def _start_live_log():
    """Abre el envío en segundo plano de logs a la consola, si hay ExecutionId."""
    global _LIVE_LOG
    if _LIVE_LOG is None:
        _LIVE_LOG = ConsoleLogStream.from_environment(
            fallback_path=Path("runs").resolve() / "console_logs_fallback.jsonl")
    return _LIVE_LOG


def _close_live_log(timeout=15.0):
    """Vacía la cola de logs pendientes (con límite de tiempo) antes de salir."""
    global _LIVE_LOG
    stream, _LIVE_LOG = _LIVE_LOG, None
    if stream is None:
        return None
    stats = stream.close(timeout=timeout)
    if stats["failed"] or stats["dropped"]:
        print(f"Logs a Robot Console · enviados {stats['sent']} · fallidos {stats['failed']}"
              f" · descartados {stats['dropped']}", file=sys.stderr)
    return stats


def _console_log(message, level="log"):
    """Deja una línea en el log de la ejecución en Robot Console (best effort, no bloquea)."""
    try:
        if _LIVE_LOG is not None:
            _LIVE_LOG.send(message, level)
            return
        from toolset.console import ConsoleExecutor

        ConsoleExecutor().log(message, level)
    except Exception:  # noqa: BLE001 - el log nunca impide arrancar
        pass


def _plan_lines(tasks, depth=0):
    """El recorrido del plan, una línea por paso, para el log de la consola."""
    lines = []
    for task in tasks:
        owner = task.get("agent") or task["kind"]
        lines.append(f"{'  ' * depth}- {preview(task['title'], 140)} [{owner}] · {task['id']}")
        if task["kind"] == "loop":
            lines.extend(_plan_lines(task.get("get_transactions", []), depth + 1))
            lines.append(f"{'  ' * (depth + 1)}Por cada {task['item_name']}:")
            lines.extend(_plan_lines(task["body"], depth + 2))
        elif task["kind"] == "conditional":
            for case in task["cases"]:
                lines.append(f"{'  ' * (depth + 1)}Caso {case['value']}:")
                lines.extend(_plan_lines(case["tasks"], depth + 2))
            if task.get("default_case"):
                lines.append(f"{'  ' * (depth + 1)}Por defecto:")
                lines.extend(_plan_lines(task["default_case"]["tasks"], depth + 2))
    return lines


_FILE_KEYS = {"path", "file", "file_path", "output_path", "output_file", "excel_path", "filename"}


def _output_files(value, found=None):
    """Rutas de archivo que aparecen en las salidas (claves tipo ``path`` o rutas existentes)."""
    found = [] if found is None else found
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, str) and key.lower() in _FILE_KEYS and item.strip():
                if item not in found:
                    found.append(item)
            else:
                _output_files(item, found)
    elif isinstance(value, list):
        for item in value[:200]:
            _output_files(item, found)
    elif isinstance(value, str) and len(value) < 400 and Path(value).suffix:
        try:
            if Path(value).is_file() and value not in found:
                found.append(value)
        except OSError:
            pass
    return found


def _log_final_result(state):
    status = state.get("status")
    lines = [f"Resultado de la ejecución: {status}"]
    for task_id, output in (state.get("outputs") or {}).items():
        lines.append(f"  {task_id}: {_result_summary(output)}")
    files = _output_files(state.get("outputs") or {})
    if files:
        lines.append("Archivos de salida:")
        lines.extend(f"  {path}" for path in files)
    _console_log("\n".join(lines), "log" if status == "completed" else "syex")
    error = state.get("error")
    if error:
        where = " · ".join(str(error[k]) for k in ("task_path", "agent_id") if error.get(k))
        _console_log(f"Error{f' en {where}' if where else ''}: "
                     f"{preview(error.get('message', error), 4000)}", "syex")


def main():
    # Lanzado por Robot Console: argv[1] trae RobotId, ExecutionId, url, token y params
    # (formato de robot-manager). Se exporta para que el agente console envíe logs y use colas.
    launch = apply_launch_arguments(sys.argv)
    unattended = launch is not None
    if unattended:
        _prepare_unattended()
        _start_live_log()
    # ---------------------------------------------------------
    # 1. DEFINIR LA TAREA
    # ---------------------------------------------------------
    # Desde la consola, la petición llega en params["request"]; en local se usa esta.
    # Sin params (p. ej. ejecución creada por la API), se usa el valor por defecto del formulario.
    request, request_source, missing_reason = (
        resolve_launch_request(launch) if unattended else (None, None, None))
    if unattended and not request:
        message = ("Robot Console no envió la petición: añade el parámetro 'request' al robot. "
                   f"{missing_reason or ''}").strip()
        print(f"❌ {message}", file=sys.stderr)
        _console_log(message, "system_exception")
        return {"status": "failed", "stage": "launch", "run_id": None,
                "error": {"message": "Falta el parámetro 'request'.", "detail": missing_reason},
                "outputs": {}}
    if request_source == "form_default":
        note = "request tomado del valor por defecto del formulario del robot"
        print(f"ℹ️  {note}: {preview(request, 300)}")
        _console_log(f"{note}: {request}")
    elif unattended:
        _console_log(f"Petición recibida: {request}")
    request = request or (
        "Go to coches.net, accept cookies if necessary, "
        "and search for an Audi Q5. "
        "Filter results with a price between 25,000 and 30,000 EUR "
        "and fewer than 200,000 kilometers. "
        "Scroll in the results pages and extract all available listing urls."
        "For every matching result, extract the URL, price, year, kilometers, color and description  "
        "Save the results into an Excel file called cochesNet.xlsx in my desktop"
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

    config = build_config(execution_run_id, execution_directory, agent_logger)
    if unattended:
        # Sin nadie delante de la terminal: las validaciones humanas van a una cola de la consola.
        human = config["configurable"].setdefault("human", {})
        if human.get("default_channel", "terminal") == "terminal":
            human["default_channel"] = "robot_console"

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
        # 3. RECONOCER LAS FUENTES Y PEDIR EL PLAN
        # -----------------------------------------------------
        # El reconocimiento nunca impide planificar: si falla, se planifica sin dossier.
        recipe_settings = resolve_recipe_settings(config)
        recipes = (RecipeStore(recipe_settings["directory"], max_failures=recipe_settings["max_failures"])
                   if recipe_settings["enabled"] else None)
        reused = recipes.load(request, Plan) if recipes else None
        if reused:
            plan, recipe = reused
            print(f"\nRECETA REUTILIZADA · {recipes.path(request)} · usos previos: {recipe['uses']}"
                  " · sin reconocimiento ni planificador")
            _console_log(f"Receta reutilizada (usos previos: {recipe['uses']}): sin reconocimiento ni planificador")
        else:
            _console_log("Reconociendo las fuentes y preparando el plan…")
            resolve_recon_settings(config)
            recon = run_recon(request, config, directory=execution_directory)
            print_recon_summary(recon)
            result = planner.invoke(
                {
                    "messages": [
                        *messages,
                        HumanMessage(content=planner_request(request, recon.dossier, check_robots=True)),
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
        _console_log("\n".join([
            f"Plan generado: {preview(plan.objective, 1000)}",
            *_plan_lines(plan.model_dump(mode="json")["tasks"]),
            *(f"Bloqueo: {preview(blocker, 500)}" for blocker in plan.blockers),
        ]))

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
            user_request=request,
            **execution_settings,
        ) as executor:
            if _LIVE_LOG is not None:
                # Inicio y fin de cada paso, reintentos y errores, en vivo en la consola.
                executor.log.logger.addHandler(ConsoleEventHandler(_LIVE_LOG))

            print("\nINICIANDO EJECUCIÓN")
            print(f"Carpeta: {execution_directory.resolve()}")
            print("Seguimiento: execution.log · Detalle: events.jsonl · Costes: cost.jsonl · Plan: plan.json")

            # Empieza a ejecutar inmediatamente.
            # Continúa hasta finalizar, fallar o alcanzar una espera.
            state = executor.run()
            # Publica las validaciones humanas (correo / Robot Console) y espera la respuesta.
            state = HumanGateway.from_config(config).drive(executor, state)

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
                # Lanzado por el runner no hay terminal: se termina con el estado tal cual.
                if not unattended:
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
            if unattended:
                _log_final_result(state)

            if recipes:
                completed = state["status"] == "completed"
                if reused:
                    recipes.record(request, ok=completed, run_id=execution_run_id)
                elif completed:
                    print(f"Receta guardada: {recipes.save(request, plan, run_id=execution_run_id).resolve()}")

            return state

    except PlannerValidationError as exc:
        error = exc.to_error()
        print("\nPLANIFICACIÓN NO RESUELTA")
        _print_execution_error(error)
        print(f"Diagnóstico: {exc.diagnostics_path}")
        _console_log(f"Planificación no resuelta: {preview(error.get('message', error), 4000)}", "syex")
        return {
            "status": "failed", "stage": "planning", "run_id": execution_run_id,
            "error": error, "outputs": {},
        }
    except Exception as exc:
        _console_log(f"Error inesperado: {type(exc).__name__}: {preview(str(exc), 4000)}", "syex")
        raise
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

    try:
        outcome = main()
    finally:
        _close_live_log()
    # Lanzado por el runner, una espera sin resolver tampoco es un final correcto.
    failed_states = {"failed", "blocked", "aborted"} | ({"waiting"} if _launched_by_console() else set())
    if isinstance(outcome, dict) and outcome.get("status") in failed_states:
        # Aviso final visible (tras el resumen de costes) y código de salida de error.
        status, stage, run_id = outcome["status"], outcome.get("stage", "execution"), outcome.get("run_id")
        print(f"\n❌ EJECUCIÓN FALLIDA · fase: {'planificación' if stage == 'planning' else stage}"
              f" · estado: {status} · run: {run_id}", file=sys.stderr)
        sys.exit(1)
