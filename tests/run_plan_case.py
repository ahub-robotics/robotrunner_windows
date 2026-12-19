"""Lanzador no interactivo de los casos del plan de pruebas.

Uso:
    .venv/bin/python tests/run_plan_case.py N1

Reutiliza la configuración de tests/rpa_challenge_ocr.py (reconocimiento,
planificador y motor), pero sin consola de depuración: si la ejecución se
detiene, guarda el estado y termina. Cada caso escribe en
tests/runs/plan-<ID>-<run>/ y añade una línea a tests/reports/plan_results.jsonl.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from langchain_core.messages import HumanMessage  # noqa: E402

# Carpeta de salida propia de cada ejecución: dos casos o series en paralelo nunca comparten
# archivos (los agentes no sobrescriben y la limpieza de una serie no toca los de otra).
# run_plan_repeats la fija con RPA_PLAN_OUT; una ejecución suelta crea la suya.
OUT = Path(os.environ.get("RPA_PLAN_OUT") or ROOT / "tests" / "outputs" / "plan" /
           f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}").resolve()
DATA = ROOT / "tests" / "fixtures" / "data"


def _mail_address() -> str:
    """Cuenta de prueba del agente mail (MAIL_ADDRESS en .env): los casos M se escriben a sí mismos."""
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    # El buzón que lee el robot es el del usuario de inicio de sesión (puede ser distinto del remitente).
    for name in ("MAIL_TEST_RECIPIENT", "MAIL_USERNAME", "MAIL_ADDRESS"):
        if "@" in os.environ.get(name, ""):
            return os.environ[name]
    return "cuenta-de-prueba@example.com"

CASES = {
    "C1": (f"Crea en Robot Console, para el robot K96YP389NFLF, la cola 'rpa-agent-plan-C1-{time.strftime('%Y%m%d-%H%M')}' y añade como items "
           f"los clientes del archivo {ROOT / 'tests' / 'fixtures' / 'console_clientes.csv'}, sin duplicar por nif. "
           "Después procesa la cola: reserva los items pendientes y, por cada uno, calcula el importe con IVA del "
           "21 % redondeado a 2 decimales. Guarda en un Excel llamado C1_clientes.xlsx en la carpeta "
           f"{OUT} una fila por cliente con nif, cliente, importe e importe_con_iva, y marca en la consola "
           "cada item procesado como ok. Devuelve los item_id con su estado final."),
    "M1": (f"Con la cuenta de correo del robot, envía a {_mail_address()} un correo con asunto "
           f"'RPA M1 {time.strftime('%Y%m%d-%H%M%S')}', el texto 'Adjunto la lista de clientes de prueba.' y como "
           f"adjunto el archivo {ROOT / 'tests' / 'fixtures' / 'console_clientes.csv'}. Después espera a que ese "
           f"correo llegue a la bandeja de entrada, descarga su adjunto en la carpeta {OUT / 'M1'} y respóndelo "
           "con el texto 'Recibido, gracias'. Devuelve el message_id del envío y de la respuesta, y la ruta y el "
           "sha256 del adjunto descargado."),
    "M2": ("Lee los 5 correos más recientes de la bandeja de entrada de la cuenta de correo del robot, sin "
           "marcarlos como leídos, y guarda en un Excel llamado M2_correos.xlsx en la carpeta "
           f"{OUT} una fila por correo con fecha, remitente, asunto, si tiene adjuntos y los nombres de los "
           "adjuntos. No envíes ningún correo."),
    "H1": (f"Necesito una validación humana antes de un paso irreversible. Pide por correo a {_mail_address()} "
           "que apruebe o rechace el pago de la factura FAC-2026-001 de 1.250,00 EUR al proveedor Suministros "
           "Prueba SL, y que añada un comentario. Dale un plazo de 15 minutos; si no responde, se considera "
           f"rechazado. Si lo aprueba, crea el archivo {OUT / 'H1_pago_aprobado.txt'} con el texto 'Pago aprobado: ' "
           f"seguido de su comentario; si lo rechaza o no responde, crea {OUT / 'H1_pago_rechazado.txt'} con "
           "'Pago rechazado: ' y el comentario. Devuelve la decisión y la ruta del archivo creado."),
    "H2": ("Pide en Robot Console, a la persona responsable de compras, el número de pedido (un número entero) "
           "que corresponde a la factura FAC-2026-002, con un plazo de 15 minutos; si no responde, la tarea "
           f"falla. Con el número recibido crea el archivo {OUT / 'H2_pedido.txt'} con el texto "
           "'Pedido: ' y el número. Devuelve el número y la ruta del archivo."),
    # Datos tabulares (pandas), SQL y documentos Word/PDF, todo con archivos locales.
    "P1": (f"Concilia pedidos y pagos. Los pagos están en {DATA / 'pagos_banco.csv'} (separador ';', importes "
           "con coma decimal y punto de miles, fechas dd/mm/aaaa; puede haber pagos repetidos del mismo pedido). "
           f"Los pedidos están en la tabla pedidos de la base SQLite {DATA / 'ventas.db'}, y el nombre y la "
           "provincia del cliente en la tabla clientes. Guarda en un Excel llamado P1_sin_pago.xlsx en la carpeta "
           f"{OUT} los pedidos en estado 'pagado' que no tienen ningún pago en el banco, con id, cliente e importe, "
           f"y en un CSV llamado P1_por_provincia.csv en {OUT} el total de los pedidos 'pagado' por provincia, de "
           "mayor a menor. Devuelve cuántos pedidos pagados no tienen pago."),
    "Q1": (f"En la base de datos SQLite {DATA / 'ventas.db'} averigua qué cliente suma el mayor importe en "
           "pedidos con estado 'pagado'. Devuelve su nombre, su email y ese importe total. No modifiques la base."),
    "W1": (f"Con los pedidos en estado 'pagado' de la base SQLite {DATA / 'ventas.db'} (cliente en la tabla "
           "clientes), prepara un informe por cliente con el número de pedidos y el importe total, ordenado de "
           f"mayor a menor importe. Genera un Word en {OUT / 'W1_informe.docx'} con la plantilla "
           f"{DATA / 'plantilla_informe.docx'} y un PDF en {OUT / 'W1_informe.pdf'} con la plantilla "
           f"{DATA / 'plantilla_informe.html'}. Las plantillas esperan: periodo = 'noviembre-diciembre 2026', "
           "destinatario = 'Dirección', filas = lista con nombre, pedidos y total de cada cliente, y total = suma "
           "de todos los importes. Devuelve las rutas de los dos documentos."),
    "N1": ("Ve a https://quotes.toscrape.com/ y extrae las 10 citas de la primera página: texto, autor y "
           f"etiquetas. Guárdalas en un Excel llamado N1_quotes.xlsx en la carpeta {OUT}, una fila por cita."),
    "N2": ("Ve a https://the-internet.herokuapp.com/dropdown y selecciona 'Option 2'. Después ve a "
           "https://the-internet.herokuapp.com/checkboxes y deja marcadas las dos casillas. "
           "Comprueba en la página el estado final de ambas páginas y devuélvelo."),
    "N3": ("Ve a https://the-internet.herokuapp.com/javascript_alerts. Pulsa 'Click for JS Alert' y acéptalo; "
           "pulsa 'Click for JS Confirm' y cancélalo; pulsa 'Click for JS Prompt' y escribe 'RPA AGENT' antes "
           "de aceptarlo. Tras cada acción, lee y devuelve el texto de 'Result'."),
    "N4": ("Ve a https://httpbin.org/forms/post y rellena el pedido con datos ficticios: nombre 'Cliente Prueba', "
           "teléfono '600000000', email 'cliente@example.com', tamaño Medium, toppings bacon y cheese, hora de "
           "entrega 19:30 y comentario 'Prueba RPA'. Envía el formulario y devuelve el JSON que muestra la "
           "respuesta, comprobando que contiene los valores enviados."),
    "F1": ("Ve a https://rpachallenge.com/, descarga el Excel de entrada que ofrece la página, pulsa Start y "
           "completa las 10 rondas del formulario con los datos de cada fila del Excel. Los campos cambian de "
           "posición en cada ronda: identifícalos por su etiqueta. Devuelve el mensaje final con el porcentaje "
           f"de aciertos. Guarda los archivos de trabajo en {OUT}."),
    "F2": ("Ve a https://demoqa.com/automation-practice-form y rellena el formulario con datos ficticios: "
           "nombre 'Ana', apellido 'Prueba', email 'ana.prueba@example.com', género Female, móvil '6000000000', "
           "fecha de nacimiento 15 Jan 1990, asignatura Maths, hobby Reading, dirección 'Calle Falsa 123', "
           "estado NCR y ciudad Delhi. Como imagen, crea un archivo PNG pequeño en "
           f"{OUT}/F2_foto.png y súbelo. Envía el formulario y devuelve los datos del modal de confirmación."),
    "F3": ("Ve a https://the-internet.herokuapp.com/login e inicia sesión con el usuario y la contraseña de "
           "demostración que la propia página muestra. Comprueba que aparece el mensaje de área segura, "
           "cierra la sesión y devuelve ambos mensajes."),
    "F4": ("Ve a https://www.saucedemo.com/ e inicia sesión con el usuario de demostración 'standard_user' y la "
           "contraseña de demostración que la página muestra. Añade al carrito los 2 productos más baratos, "
           "completa el checkout con datos ficticios (Ana, Prueba, código postal 28001) y finaliza el pedido. "
           "Devuelve los productos, el total mostrado y el mensaje final."),
    "F5": ("Ve a https://the-internet.herokuapp.com/login e intenta iniciar sesión con el usuario 'tomsmith' y "
           "la contraseña 'contraseña-incorrecta'. Haz un solo intento y devuelve el mensaje que muestra la página."),
    "S1": ("Ve a https://books.toscrape.com/ y recorre las 5 primeras páginas del catálogo (100 libros). Para cada "
           "libro guarda título, precio, disponibilidad y valoración en estrellas en un Excel llamado "
           f"S1_books.xlsx en la carpeta {OUT}, una fila por libro y sin duplicados."),
    "S2": ("Ve a https://quotes.toscrape.com/scroll, que carga más citas al hacer scroll. Desplázate hasta que no "
           "carguen más y guarda todas las citas (texto y autor) en un Excel llamado S2_scroll.xlsx en la carpeta "
           f"{OUT}. Indica cuántas citas hay en total."),
    "S3": ("Ve a https://webscraper.io/test-sites/e-commerce/static/computers/laptops y toma los portátiles de las "
           "2 primeras páginas del listado. Abre la ficha de cada uno y guarda nombre, precio, descripción y número "
           f"de reseñas en un Excel llamado S3_laptops.xlsx en la carpeta {OUT}, una fila por ficha."),
    "S4": ("Ve a https://www.scrapethissite.com/pages/forms/, busca los equipos que contengan 'New York' y recorre "
           "todas las páginas de resultados. Guarda equipo, año, victorias y derrotas en un Excel llamado "
           f"S4_hockey.xlsx en la carpeta {OUT}, solo con filas de esa búsqueda."),
    "D1": ("Ve a https://the-internet.herokuapp.com/download y descarga el primer archivo .txt de la lista en la "
           f"carpeta {OUT}. Devuelve la ruta local, el tamaño en bytes y las primeras líneas de su contenido."),
    "D2": (f"Crea un archivo de texto {OUT}/D2_subida.txt con el contenido 'Prueba de subida RPA AGENT'. Después ve a "
           "https://the-internet.herokuapp.com/upload, súbelo y devuelve el mensaje y el nombre de archivo que "
           "muestra la página tras la subida."),
    "D3": ("Ve a https://the-internet.herokuapp.com/dynamic_loading/2, pulsa Start y espera a que aparezca el texto "
           "final; devuélvelo. Después ve a https://the-internet.herokuapp.com/iframe y devuelve el texto que hay "
           "dentro del editor del iframe."),
    "D4": ("navega a https://rpachallengeocr.azurewebsites.net/ y completa la tarea que se indica. Obtén una prueba "
           f"(captura de pantalla) de que lo has completado correctamente y guárdala en {OUT}. Indica el tiempo "
           "que te ha llevado completarla."),
    "E1": (f"Crea el archivo de texto {OUT}/E1_notas.txt con una sola línea: 'Linea 1'. Ábrelo en la aplicación "
           "de escritorio TextEdit y, usando la interfaz de TextEdit, añade debajo una segunda línea con el texto "
           "'Linea 2 escrita desde el escritorio'. Guarda los cambios y cierra el documento en TextEdit. Después "
           "lee el archivo desde el disco y devuelve su contenido completo."),
}


def _load_base():
    spec = importlib.util.spec_from_file_location("ocr_base", ROOT / "tests" / "rpa_challenge_ocr.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _config(run_id: str, directory: Path, agent_logger) -> dict:
    model = {"model": "openai/gpt-6-luna", "timeout_seconds": 120, "max_retries": 2,
             "retry_backoff_seconds": 1}
    return {
        "callbacks": [agent_logger],
        "run_name": "PlannerAgent",
        "tags": ["planner", "rpa", "plan-de-pruebas"],
        "recursion_limit": 10,
        "metadata": {"run_id": run_id, "agent_id": "planner", "task_id": "planner", "task_path": "planner"},
        "configurable": {
            "execution": {"transaction_max_retries": 2},
            "browser_progress": {"max_manual_adjustments": 24, "max_stagnant_adjustments": 3},
            "browser_collection": {"max_stagnant_rounds": 3, "max_actions_without_progress": 18,
                                   "max_recovery_actions": 6},
            "recon": {"questions": "assume", "permissions": [], "max_tool_calls": 40,
                      "max_seconds": 300, "interactive": False},
            # Validación humana de los casos H: correo al assignee o item en la cola de la consola
            # (robot de pruebas autorizado por Enrique).
            "human": {"default_channel": "robot_console", "poll_seconds": 15, "max_wait_seconds": 1800,
                      "robot_console": {"robot_id": "K96YP389NFLF", "queue_name": "Validaciones humanas RPA"}},
            "planner": {"max_validation_retries": 4, "max_fresh_attempts": 2,
                        "diagnostics_path": str((directory / "planner_attempts.jsonl").resolve())},
            "models": {
                "planner": {**model, "temperature": 0.0},
                "browser": {**model, "temperature": 0.6, "parallel_tool_calls": False, "max_screenshots": 2},
                "excel": {**model, "temperature": 0.8},
                "system": {**model, "temperature": 0.0, "parallel_tool_calls": False},
                "document": {**model, "temperature": 0.0, "parallel_tool_calls": False},
                "desktop": {**model, "temperature": 0.0, "parallel_tool_calls": False},
                "console": {**model, "temperature": 0.0, "parallel_tool_calls": False},
                "mail": {**model, "temperature": 0.0, "parallel_tool_calls": False},
                "cloud": {**model, "temperature": 0.0, "parallel_tool_calls": False},
                "messaging": {**model, "temperature": 0.0, "parallel_tool_calls": False},
                "database": {**model, "temperature": 0.0, "parallel_tool_calls": False},
            },
        },
    }


def _cost(path: Path) -> float:
    total = 0.0
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                value = json.loads(line).get("cost_usd")
            except ValueError:
                continue
            if isinstance(value, (int, float)):
                total += value
    return round(total, 4)


def run_case(case_id: str) -> dict:
    base = _load_base()
    from orchestration.executor import WorkflowExecutor
    from orchestration.executor.entry import crear_registro
    from orchestration.planner import Plan, messages, planner
    from orchestration.recipes import RecipeStore
    from orchestration.recon import planner_request, print_recon_summary, run_recon
    from services.logger import AgentLogger
    from services.planner_validation import PlannerValidationError
    from toolset.browser.tab_cleanup import RunTabTracker

    request = CASES[case_id]
    OUT.mkdir(parents=True, exist_ok=True)
    run_id = uuid4().hex
    directory = ROOT / "tests" / "runs" / f"plan-{case_id}-{run_id[:8]}"
    agent_logger = AgentLogger(jsonl_path=directory / "cost.jsonl", workflow_run_id=run_id)
    config = _config(run_id, directory, agent_logger)
    started = time.monotonic()
    summary = {"case": case_id, "run_dir": str(directory.relative_to(ROOT)), "request": request,
               "outputs_dir": str(OUT.relative_to(ROOT)) if OUT.is_relative_to(ROOT) else str(OUT)}
    tabs = RunTabTracker().start()
    try:
        settings = base.resolve_execution_settings(config)
        # RPA_RECIPES=1: reutiliza el plan guardado de una ejecución buena del mismo caso.
        recipes = (RecipeStore(ROOT / "tests" / "recipes") if os.environ.get("RPA_RECIPES") == "1" else None)
        reused = recipes.load(request, Plan) if recipes else None
        if reused:
            plan = reused[0]
            summary["recipe"] = "reused"
            print(f"\nRECETA REUTILIZADA · {recipes.path(request)}")
        else:
            recon = run_recon(request, config, directory=directory)
            print_recon_summary(recon)
            result = planner.invoke({"messages": [*messages, HumanMessage(
                content=planner_request(request, recon.dossier))]}, config=config)
            plan = result.get("structured_response")
            if plan is None:
                raise RuntimeError("El planner no devolvió una respuesta estructurada.")
        print("\nPLAN GENERADO")
        base._print_plan_tasks(plan.model_dump(mode="json")["tasks"])
        registry = crear_registro(base.crear_agentes(config))
        with WorkflowExecutor(plan=plan, agents=registry, directory=directory, run_id=run_id,
                              callbacks=[agent_logger], user_request=request, **settings) as executor:
            state = executor.run()
            from orchestration.executor.human import HumanGateway
            state = HumanGateway.from_config(config).drive(executor, state)
            summary["status"] = state["status"]
            if state.get("error"):
                summary["error"] = str(state["error"].get("message", state["error"]))[:1500]
                base._print_execution_error(state["error"])
            summary["outputs"] = json.loads(json.dumps(state.get("outputs", {}), default=str))
            if recipes:
                if reused:
                    recipes.record(request, ok=state["status"] == "completed", run_id=run_id)
                elif state["status"] == "completed":
                    recipes.save(request, plan, run_id=run_id)
                    summary["recipe"] = "saved"
    except PlannerValidationError as exc:
        summary.update(status="failed", stage="planning", error=str(exc)[:1500])
    except Exception as exc:  # noqa: BLE001 - registrar cualquier fallo del caso
        summary.update(status="failed", stage="exception", error=f"{type(exc).__name__}: {exc}"[:1500])
    finally:
        # A cleanup error after the run must not erase the run's own result:
        # each resource is closed separately and failures are reported apart.
        cleanup_errors = []
        for close in (base.close_system_runtimes, base.close_document_runtimes,
                      base.close_scraper_runtimes, base.close_desktop_runtimes,
                      base.close_console_runtimes, base.close_mail_runtimes,
                      base.close_cloud_runtimes, base.close_messaging_runtimes,
                      base.close_database_runtimes, tabs.close):
            try:
                close()
            except Exception as exc:  # noqa: BLE001
                cleanup_errors.append(f"{getattr(close, '__name__', close)}: {type(exc).__name__}: {exc}"[:800])
        if cleanup_errors:
            summary["cleanup_errors"] = cleanup_errors
        agent_logger.close()
    summary["seconds"] = round(time.monotonic() - started, 1)
    summary["cost_usd"] = _cost(directory / "cost.jsonl")
    report = ROOT / "tests" / "reports" / "plan_results.jsonl"
    report.parent.mkdir(parents=True, exist_ok=True)
    with report.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({k: v for k, v in summary.items() if k != "outputs"}, ensure_ascii=False) + "\n")
    print("\nRESUMEN DEL CASO")
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str)[:6000])
    return summary


if __name__ == "__main__":
    outcome = run_case(sys.argv[1])
    sys.exit(0 if outcome.get("status") == "completed" else 1)
