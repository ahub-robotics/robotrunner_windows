"""
Celery Tasks for Robot Runner

Este módulo define las tareas de Celery para ejecutar robots de manera asíncrona.

Tareas:
    - run_robot_task: Tarea principal que ejecuta un robot
    - cleanup_old_executions: Tarea periódica para limpiar ejecuciones antiguas
"""
import datetime
import os
import subprocess
import time

from shared.celery_app.config import celery_app
from shared.config.loader import get_config_data
from .server import Server


# Como servicio de Windows los print() se pierden: los pasos de la ruta RDP se
# escriben también en este archivo.
_TASK_LOG = os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"),
                         "RobotRunner", "logs", "tasks.log")
# Instalar las dependencias de un robot grande (p. ej. LangChain) tarda minutos.
_SETUP_TIMEOUT_SECONDS = int(os.environ.get("ROBOT_RUNNER_SETUP_TIMEOUT", "1800"))


def _task_log(message):
    line = f"{datetime.datetime.now().isoformat(timespec='seconds')} {message}"
    print(line)
    try:
        os.makedirs(os.path.dirname(_TASK_LOG), exist_ok=True)
        with open(_TASK_LOG, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def _prepare_robot_environment(server):
    """Crea el venv del robot e instala requirements.txt (en la sesión 0, sin GUI).

    En la ruta normal lo hace Runner.run_robot(); en la ruta RDP el proceso se lanza
    directamente con venv\\Scripts\\python.exe dentro de la sesión, así que el
    entorno tiene que existir antes de despachar.
    """
    server.send_log("Setting up virtual environment and dependencies")
    setup_cmd = " && ".join(server.build_setup_commands())
    _task_log(f"[TASK] setup: {setup_cmd}")
    try:
        result = subprocess.run(setup_cmd, shell=True, capture_output=True, text=True,
                                encoding="utf-8", errors="replace",
                                timeout=_SETUP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Setup timeout after {_SETUP_TIMEOUT_SECONDS}s") from exc
    if result.returncode != 0:
        tail = (result.stderr or result.stdout or "").strip()[-2000:]
        raise RuntimeError(f"Setup failed (exit {result.returncode}): {tail}")
    server.send_log("Environment setup completed successfully")


# acks_late=False: el mensaje se confirma al recibirlo. Una ejecución de robot dura a menudo más que
# el consumer_timeout de RabbitMQ (30 min); con acks_late el broker cerraba el canal del worker a los
# 30 min y la tarea volvía a la cola para repetirse (sesiones, navegación y correos otra vez).
# El execution_lock ya impide que se solapen dos ejecuciones.
@celery_app.task(bind=True, name='executors.tasks.run_robot_task', acks_late=False,
                 reject_on_worker_lost=False)
def run_robot_task(self, data):
    """
    Tarea de Celery que ejecuta un robot.

    Args:
        self: Task instance (bind=True)
        data: Diccionario con datos de ejecución (robot, execution, branch, params)

    Returns:
        dict: Resultado de la ejecución con exit_code y status
    """
    execution_id = data.get('execution_id')
    task_id = self.request.id

    from executors.execution_lock import ExecutionBusy, hold
    try:
        with hold(execution_id):
            return _run_robot_task(self, data, execution_id, task_id)
    except ExecutionBusy as busy:
        # /run ya rechaza si hay otra en marcha; esto cubre la carrera entre dos peticiones.
        _task_log(f"[TASK] {execution_id}: rechazada, máquina ocupada por {busy.holder}")
        try:
            server = Server(get_config_data())
            server.execution_id = execution_id
            server.set_robot(data)
            server.send_log(f"Machine busy: execution {busy.holder} is still running on this machine; "
                            f"this one was not started", "syex")
            server.set_status("fail")
        except Exception as report_error:
            _task_log(f"[TASK] {execution_id}: no se pudo informar del rechazo: {report_error}")
        return {'execution_id': execution_id, 'task_id': task_id, 'exit_code': 1,
                'status': 'failed', 'error': str(busy)}


def _run_robot_task(self, data, execution_id, task_id):

    print(f"[TASK] Iniciando tarea Celery")
    print(f"[TASK] - Task ID: {task_id}")
    print(f"[TASK] - Execution ID: {execution_id}")

    try:
        # Importar state_manager aquí para evitar importación circular
        from shared.state.state import get_state_manager

        state_manager = get_state_manager()

        # IMPORTANTE: NO sobrescribir el estado aquí - ya está establecido desde /run
        # Solo actualizar que la tarea Celery inició (agregar started_at si no existe)
        existing_state = state_manager.get_execution_state(execution_id)
        if existing_state and not existing_state.get('started_at'):
            state_manager.save_execution_state(execution_id, {
                'started_at': time.time()
            })

        print(f"[TASK] Creando instancia de Server")
        # Crear instancia de Server con configuración
        config = get_config_data()
        server = Server(config)

        # Configurar execution_id en el server
        server.execution_id = execution_id

        # ------------------------------------------------------------------
        # Ruta OPCIONAL: ejecutar dentro de una sesión RDP desatendida.
        # Desactivada por defecto. Se activa con ROBOT_RUNNER_USE_RDP_SESSION=1
        # o con "use_rdp_session": true en el payload del trabajo.
        # Necesaria cuando el worker corre como servicio (sesión 0) y el robot
        # usa Selenium / PyAutoGUI / pywinauto.
        # Ver docs/rdp-sessions/architecture.md
        # ------------------------------------------------------------------
        try:
            from executors.rdp_dispatch import (
                dispatch_to_rdp_session,
                rdp_dispatch_enabled,
            )
            use_rdp = rdp_dispatch_enabled(data)
        except Exception as import_error:  # pragma: no cover - subsistema ausente
            print(f"[TASK] Subsistema RDP no disponible: {import_error}")
            use_rdp = False

        if use_rdp:
            _task_log(f"[TASK] {execution_id}: despachando a sesión RDP desatendida")
            # La consola debe ver la máquina ocupada durante toda la ejecución.
            try:
                server.change_status("running", notify_remote=True, execution_id=execution_id)
            except Exception as status_error:
                _task_log(f"[TASK] {execution_id}: no se pudo marcar la máquina como ocupada: {status_error}")
            # Preparar el repositorio y el venv en la sesión 0 (no necesitan GUI);
            # el robot en sí se ejecutará dentro de la sesión interactiva.
            try:
                server.set_robot(data)
                server.send_log("Execution Started (unattended RDP session)")
                server.copy_repo()
                _prepare_robot_environment(server)
                from executors.rdp_dispatch import resolve_windows_user
                server.send_log(f"Starting robot in RDP session as {resolve_windows_user(data)}")
                _task_log(f"[TASK] {execution_id}: enviando al servicio RDP")
                rdp_result = dispatch_to_rdp_session(
                    server.build_run_argv(), data,
                    timeout_seconds=float(data.get('timeout_seconds') or 3600),
                )
                _task_log(f"[TASK] {execution_id}: resultado RDP {rdp_result}")
                if rdp_result.get('status') != 'completed' and rdp_result.get('error'):
                    server.send_log(f"RDP session: {rdp_result['error']}", "syex")
            except Exception as rdp_error:
                # Sin esto la excepción solo llegaba a un print perdido y la consola
                # dejaba la ejecución en «working» para siempre.
                import traceback
                _task_log(f"[TASK] {execution_id}: error en la ruta RDP: {rdp_error}\n"
                          f"{traceback.format_exc()}")
                try:
                    server.send_log(f"RDP execution failed: {rdp_error}", "syex")
                except Exception:
                    pass
                rdp_result = {'status': 'failed', 'exit_code': 1, 'error': str(rdp_error)}

            exit_code = int(rdp_result.get('exit_code', 1))
            final_status = 'completed' if rdp_result.get('status') == 'completed' \
                else 'failed'
            state_manager.save_execution_state(execution_id, {
                'status': final_status,
                'exit_code': exit_code,
                'session_id': rdp_result.get('session_id'),
                'finished_at': time.time(),
            })
            server.set_execution_result(exit_code)
            # Igual que Runner.run_robot(): la consola recibe el estado final.
            try:
                server.set_status("ok" if exit_code == 0 else "fail")
            except Exception as status_error:
                _task_log(f"[TASK] {execution_id}: no se pudo enviar el estado final: {status_error}")
            server.change_status("free", notify_remote=True)
            print(f"[TASK] ✅ Sesión RDP finalizada: {final_status} "
                  f"(exit_code={exit_code})")
            return {
                'execution_id': execution_id,
                'task_id': task_id,
                'exit_code': exit_code,
                'status': final_status,
                'session_id': rdp_result.get('session_id'),
            }

        print(f"[TASK] Ejecutando robot (bloqueante)")
        # Ejecutar robot (bloqueante) - esto llama a server.run(data)
        server.run(data)

        print(f"[TASK] Robot ejecutado, obteniendo exit code")
        # Obtener exit code guardado por server.run()
        exit_code = getattr(server, 'last_exit_code', None)

        if exit_code is None:
            print(f"[TASK] ⚠️  No se pudo obtener exit code, asumiendo error")
            exit_code = 1  # Error por defecto

        print(f"[TASK] Exit code: {exit_code}")

        # Determinar estado final
        if exit_code == 0:
            final_status = 'completed'
        elif exit_code == 15:
            final_status = 'completed'  # Detenido grácilmente
        else:
            final_status = 'failed'

        # Actualizar estado final en el state backend
        state_manager.save_execution_state(execution_id, {
            'status': final_status,
            'exit_code': exit_code,
            'finished_at': time.time()
        })

        print(f"[TASK] ✅ Tarea completada: {final_status} (exit_code={exit_code})")

        return {
            'execution_id': execution_id,
            'task_id': task_id,
            'exit_code': exit_code,
            'status': final_status
        }

    except Exception as e:
        print(f"[TASK] ❌ Error en tarea: {e}")
        import traceback
        traceback.print_exc()

        # Actualizar estado de error en el state backend
        try:
            from shared.state.state import get_state_manager
            state_manager = get_state_manager()
            state_manager.save_execution_state(execution_id, {
                'status': 'failed',
                'exit_code': 1,
                'error': str(e),
                'finished_at': time.time()
            })
        except Exception as state_error:
            print(f"[TASK] ⚠️  No se pudo actualizar estado de error en backend: {state_error}")

        # Re-raise la excepción para que Celery la marque como fallida
        raise


@celery_app.task(name='executors.tasks.cleanup_old_executions')
def cleanup_old_executions(max_age_hours=24):
    """
    Tarea periódica para limpiar ejecuciones antiguas del state backend.

    Args:
        max_age_hours: Edad máxima en horas (por defecto 24h)

    Returns:
        dict: Número de ejecuciones eliminadas
    """
    try:
        from shared.state.state import get_state_manager
        import time

        state_manager = get_state_manager()

        print(f"[CLEANUP] Iniciando limpieza de ejecuciones > {max_age_hours}h")

        # Obtener todas las claves de ejecuciones
        execution_keys = state_manager.keys('execution:*')

        # Filtrar solo las claves principales (no :pause_control)
        execution_keys = [k.decode('utf-8') if isinstance(k, bytes) else k
                         for k in execution_keys
                         if ':pause_control' not in (k.decode('utf-8') if isinstance(k, bytes) else k)]

        deleted_count = 0
        now = time.time()
        max_age_seconds = max_age_hours * 3600

        for key in execution_keys:
            # Obtener información de la ejecución
            exec_data = state_manager.hgetall(key)

            if not exec_data:
                continue

            # Decodificar datos
            exec_data = {k.decode('utf-8') if isinstance(k, bytes) else k:
                        v.decode('utf-8') if isinstance(v, bytes) else v
                        for k, v in exec_data.items()}

            # Verificar edad
            finished_at = exec_data.get('finished_at')
            if finished_at:
                try:
                    age = now - float(finished_at)
                    if age > max_age_seconds:
                        # Eliminar clave de ejecución y control de pausa
                        execution_id = key.replace('execution:', '')
                        state_manager.delete(key, f'execution:{execution_id}:pause_control')
                        deleted_count += 1
                        print(f"[CLEANUP] Eliminada ejecución antigua: {execution_id} (edad: {age/3600:.1f}h)")
                except (ValueError, TypeError):
                    print(f"[CLEANUP] ⚠️  Error al parsear finished_at para {key}")

        print(f"[CLEANUP] ✅ Limpieza completada: {deleted_count} ejecuciones eliminadas")

        return {
            'deleted_count': deleted_count,
            'checked_count': len(execution_keys)
        }

    except Exception as e:
        print(f"[CLEANUP] ❌ Error en limpieza: {e}")
        import traceback
        traceback.print_exc()
        raise
