"""Bloqueo de archivos entre procesos que funciona en macOS, Linux y Windows.

En POSIX usa ``fcntl.flock``; en Windows, ``msvcrt.locking`` sobre el primer byte del archivo.
Con ``blocking=False`` un archivo ocupado lanza ``BlockingIOError`` en las dos plataformas.
"""
from __future__ import annotations

import os
import time

if os.name == "nt":
    import msvcrt

    def _fileno(handle) -> int:
        return handle if isinstance(handle, int) else handle.fileno()

    def lock_file(handle, *, blocking: bool = True, poll: float = 0.05) -> None:
        fd = _fileno(handle)
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if not blocking:
                    raise BlockingIOError(str(exc)) from exc
                time.sleep(poll)

    def unlock_file(handle) -> None:
        fd = _fileno(handle)
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
else:
    import fcntl

    def lock_file(handle, *, blocking: bool = True, poll: float = 0.05) -> None:
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        fcntl.flock(handle, flags)

    def unlock_file(handle) -> None:
        fcntl.flock(handle, fcntl.LOCK_UN)
