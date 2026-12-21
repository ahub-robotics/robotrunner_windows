"""Una sola ejecución de robot a la vez en esta máquina.

El venv del robot, su carpeta y la sesión de escritorio son compartidos: dos ejecuciones a la vez
se pisan (p. ej. «python -m venv» falla con Errno 13 porque la otra usa venv\\Scripts\\python.exe).

El bloqueo es un archivo con bloqueo del sistema (msvcrt en Windows, flock en POSIX), así que vale
entre hilos y entre procesos (API y worker de Celery separados). El id de la ejecución que lo tiene
se guarda en un archivo aparte, legible mientras el bloqueo está tomado.
"""
from __future__ import annotations

import os
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

_THREAD_LOCK = threading.Lock()


class ExecutionBusy(RuntimeError):
    """Ya hay una ejecución en marcha en esta máquina."""

    def __init__(self, holder: str | None):
        self.holder = holder
        super().__init__(f"machine busy: execution {holder or 'desconocida'} is still running")


def _directory() -> Path:
    configured = os.environ.get("ROBOT_RUNNER_LOCK_DIR")
    if configured:
        return Path(configured)
    if os.name == "nt":
        return Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "RobotRunner"
    return Path(tempfile.gettempdir()) / "robotrunner"


def _paths() -> tuple[Path, Path]:
    directory = _directory()
    directory.mkdir(parents=True, exist_ok=True)
    return directory / "execution.lock", directory / "execution.holder"


def _try_lock(handle) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(handle) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


def _holder(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


@contextmanager
def hold(execution_id: str):
    """Toma el bloqueo para ``execution_id`` o lanza ExecutionBusy con quién lo tiene."""
    lock_path, holder_path = _paths()
    if not _THREAD_LOCK.acquire(blocking=False):
        raise ExecutionBusy(_holder(holder_path))
    handle = None
    try:
        handle = open(lock_path, "a+b")
        if not _try_lock(handle):
            raise ExecutionBusy(_holder(holder_path))
        holder_path.write_text(str(execution_id), encoding="utf-8")
        try:
            yield
        finally:
            try:
                holder_path.write_text("", encoding="utf-8")
            except OSError:
                pass
            _unlock(handle)
    finally:
        if handle is not None:
            handle.close()
        _THREAD_LOCK.release()


def running_execution() -> str | None:
    """Id de la ejecución en marcha, o None si la máquina está libre."""
    lock_path, holder_path = _paths()
    if not _THREAD_LOCK.acquire(blocking=False):
        return _holder(holder_path) or "unknown"
    try:
        with open(lock_path, "a+b") as handle:
            if _try_lock(handle):
                _unlock(handle)
                return None
            return _holder(holder_path) or "unknown"
    finally:
        _THREAD_LOCK.release()
