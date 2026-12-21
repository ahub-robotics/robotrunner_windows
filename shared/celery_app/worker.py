"""
Celery Worker Thread Integration for Gunicorn

Este módulo permite ejecutar workers de Celery como threads dentro de los workers
de Gunicorn, evitando la necesidad de procesos separados.

Cada worker de Gunicorn tiene su propio thread de Celery worker.
"""
import threading
import sys

from .config import celery_app

# IMPORTANTE: Importar tasks para registrarlos con Celery
try:
    from executors import tasks  # noqa: F401
    from streaming import tasks as streaming_tasks  # noqa: F401
except ImportError:
    # During migration, these may not be available yet
    pass

# Variable global para almacenar el thread del worker
_celery_worker_thread = None


class CeleryWorkerThread(threading.Thread):
    """Thread que ejecuta un worker de Celery."""

    def __init__(self):
        """Inicializa el thread del worker."""
        super().__init__(daemon=True, name='CeleryWorker')
        self._stop_event = threading.Event()

    def run(self):
        """
        Ejecuta el worker de Celery en este thread.

        El worker se ejecuta hasta que se llame a stop().
        """
        print(f"[CELERY-WORKER] 🚀 Iniciando worker de Celery en thread: {threading.current_thread().name}")

        try:
            import os
            import platform

            # Generar hostname único para evitar conflictos de nombre de nodo
            # Formato: celery@hostname-PID-TID
            hostname = platform.node()
            pid = os.getpid()
            tid = threading.get_ident()
            unique_hostname = f"{hostname}-{pid}-{tid}"

            print(f"[CELERY-WORKER] 🏷️  Hostname único: celery@{unique_hostname}")

            # Argumentos para el worker de Celery
            worker_args = [
                'worker',
                f'--hostname=celery@{unique_hostname}',  # Hostname único por worker
                '--loglevel=info',
                '--pool=threads',  # CRÍTICO: pool 'threads' para concurrencia real
                '--concurrency=2',  # 2 tareas concurrentes: ejecución + streaming
                '--without-heartbeat',  # Sin heartbeat para evitar problemas con threads
                '--without-gossip',  # Sin gossip para simplificar
                '--without-mingle',  # Sin mingle para evitar delays
            ]

            # Iniciar worker de Celery
            # Nota: worker_main() es bloqueante hasta que el worker se detenga
            celery_app.worker_main(argv=worker_args)

        except Exception as e:
            print(f"[CELERY-WORKER] ❌ Error en worker de Celery: {e}")
            import traceback
            traceback.print_exc()

        print(f"[CELERY-WORKER] ⛔ Worker de Celery detenido")

    def stop(self):
        """
        Detiene el worker de Celery.

        Envía señal de parada al worker.
        """
        print(f"[CELERY-WORKER] 🛑 Deteniendo worker de Celery...")
        self._stop_event.set()

        try:
            # Intentar detener el worker grácilmente
            celery_app.control.shutdown()
        except Exception as e:
            print(f"[CELERY-WORKER] ⚠️  Error al detener worker: {e}")


def start_celery_worker_thread():
    """
    Inicia el thread del worker de Celery.

    Esta función debe llamarse desde el hook post_worker_init de Gunicorn.
    Cada worker de Gunicorn tendrá su propio thread de Celery worker.

    Returns:
        CeleryWorkerThread: El thread iniciado
    """
    global _celery_worker_thread

    # Verificar que no haya un worker ya corriendo
    if _celery_worker_thread is not None and _celery_worker_thread.is_alive():
        print(f"[CELERY-WORKER] ⚠️  Ya hay un worker de Celery corriendo")
        return _celery_worker_thread

    print(f"[CELERY-WORKER] 📡 Iniciando worker de Celery en worker de Gunicorn (PID: {threading.get_ident()})")

    try:
        # Crear y iniciar thread del worker
        _celery_worker_thread = CeleryWorkerThread()
        _celery_worker_thread.start()

        print(f"[CELERY-WORKER] ✅ Worker de Celery iniciado")

        return _celery_worker_thread

    except Exception as e:
        print(f"[CELERY-WORKER] ❌ Error al iniciar worker de Celery: {e}")
        import traceback
        traceback.print_exc()
        raise


def stop_celery_worker_thread():
    """
    Detiene el thread del worker de Celery.

    Esta función debe llamarse desde el hook worker_exit de Gunicorn.

    Returns:
        bool: True si se detuvo exitosamente, False si no había worker corriendo
    """
    global _celery_worker_thread

    if _celery_worker_thread is None or not _celery_worker_thread.is_alive():
        print(f"[CELERY-WORKER] ⚠️  No hay worker de Celery corriendo")
        return False

    print(f"[CELERY-WORKER] 🛑 Deteniendo worker de Celery...")

    try:
        # Detener el worker
        _celery_worker_thread.stop()

        # Esperar a que termine (timeout de 5 segundos)
        _celery_worker_thread.join(timeout=5)

        if _celery_worker_thread.is_alive():
            print(f"[CELERY-WORKER] ⚠️  Worker no terminó en el timeout, forzando salida")
        else:
            print(f"[CELERY-WORKER] ✅ Worker de Celery detenido exitosamente")

        # Limpiar referencia
        _celery_worker_thread = None

        return True

    except Exception as e:
        print(f"[CELERY-WORKER] ❌ Error al detener worker de Celery: {e}")
        import traceback
        traceback.print_exc()
        return False


def is_worker_running():
    """
    Verifica si el worker de Celery está corriendo.

    Returns:
        bool: True si el worker está corriendo, False en caso contrario
    """
    global _celery_worker_thread
    return _celery_worker_thread is not None and _celery_worker_thread.is_alive()


# ---------------------------------------------------------------------------
# Vigilante del worker
# ---------------------------------------------------------------------------
# Si RabbitMQ cierra el canal del worker (por ejemplo, consumer_timeout de 30 min con
# una tarea larga), el hilo del worker puede seguir vivo pero sin consumir: la cola
# acumula ejecuciones con 0 consumidores y la consola las ve "working" sin logs.
# El vigilante lo detecta y arranca un worker nuevo en un hilo nuevo.

WATCHDOG_INTERVAL_SECONDS = 60
WATCHDOG_FAILURES_BEFORE_RESTART = 2
WATCHDOG_RESTART_COOLDOWN_SECONDS = 300


def queue_consumers(queue_name='celery'):
    """Devuelve (mensajes, consumidores) de la cola del broker."""
    with celery_app.connection_for_read() as conn:
        result = conn.default_channel.queue_declare(queue_name, passive=True)
        return result.message_count, result.consumer_count


def restart_celery_worker_thread():
    """Arranca un worker nuevo. El anterior, si sigue vivo, se intenta parar sin esperar."""
    global _celery_worker_thread
    old = _celery_worker_thread
    if old is not None and old.is_alive():
        try:
            old.stop()
        except Exception as exc:  # pragma: no cover - mejor esfuerzo
            print(f"[CELERY-WATCHDOG] ⚠️  No se pudo parar el worker anterior: {exc}")
    _celery_worker_thread = None
    return start_celery_worker_thread()


class CeleryWorkerWatchdog(threading.Thread):
    """Comprueba cada minuto que el worker consume de la cola y lo reinicia si no."""

    def __init__(self, check=None, restart=None, is_alive=None, log=print,
                 interval=WATCHDOG_INTERVAL_SECONDS,
                 failures_before_restart=WATCHDOG_FAILURES_BEFORE_RESTART,
                 cooldown=WATCHDOG_RESTART_COOLDOWN_SECONDS, clock=None):
        super().__init__(daemon=True, name='CeleryWorkerWatchdog')
        import time as _time
        self._check = check or queue_consumers
        self._restart = restart or restart_celery_worker_thread
        self._is_alive = is_alive or is_worker_running
        self._log = log
        self._interval = interval
        self._failures_before_restart = failures_before_restart
        self._cooldown = cooldown
        self._clock = clock or _time.monotonic
        self._stop_event = threading.Event()
        self._failures = 0
        self._last_restart = None

    def check_once(self):
        """Una comprobación. Devuelve True si ha reiniciado el worker."""
        try:
            messages, consumers = self._check()
        except Exception as exc:
            self._log(f"[CELERY-WATCHDOG] ⚠️  No se pudo consultar la cola: {exc}")
            return False
        healthy = self._is_alive() and consumers > 0
        if healthy:
            self._failures = 0
            return False
        self._failures += 1
        self._log(f"[CELERY-WATCHDOG] ⚠️  Worker sin consumir: {consumers} consumidores, "
                  f"{messages} mensajes en cola ({self._failures}/{self._failures_before_restart})")
        if self._failures < self._failures_before_restart:
            return False
        now = self._clock()
        if self._last_restart is not None and now - self._last_restart < self._cooldown:
            return False
        self._log("[CELERY-WATCHDOG] 🔄 Reiniciando el worker de Celery")
        try:
            self._restart()
        except Exception as exc:
            self._log(f"[CELERY-WATCHDOG] ❌ Error al reiniciar el worker: {exc}")
        self._last_restart = now
        self._failures = 0
        return True

    def run(self):
        # Dar tiempo al worker a conectarse antes de la primera comprobación.
        while not self._stop_event.wait(self._interval):
            self.check_once()

    def stop(self):
        self._stop_event.set()


_celery_watchdog = None


def start_celery_watchdog():
    global _celery_watchdog
    if _celery_watchdog is not None and _celery_watchdog.is_alive():
        return _celery_watchdog
    _celery_watchdog = CeleryWorkerWatchdog()
    _celery_watchdog.start()
    return _celery_watchdog


def stop_celery_watchdog():
    global _celery_watchdog
    if _celery_watchdog is not None:
        _celery_watchdog.stop()
        _celery_watchdog = None
