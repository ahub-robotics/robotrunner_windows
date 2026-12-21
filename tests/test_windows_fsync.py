"""fsync en Windows: _commit exige acceso de escritura; abrir en "rb" da EBADF."""
import os

import pytest

from toolset.system import common


def _windows_like_fsync(monkeypatch):
    """Simula Windows: os.name 'nt' y fsync que falla con EBADF si el archivo no admite escritura."""
    real = os.fsync
    calls = []

    def fsync(fd):
        import fcntl
        flags = fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE
        if flags == os.O_RDONLY:
            raise OSError(9, "Bad file descriptor")
        calls.append(fd)
        return real(fd)

    monkeypatch.setattr(common, "_on_windows", lambda: True)
    monkeypatch.setattr(common.os, "fsync", fsync)
    return calls


@pytest.mark.skipif(os.name == "nt", reason="la simulación usa fcntl")
def test_fsync_file_opens_writable_on_windows(tmp_path, monkeypatch):
    target = tmp_path / "a.bin"
    target.write_bytes(b"datos")
    calls = _windows_like_fsync(monkeypatch)
    common.fsync_file(target)
    assert calls and target.read_bytes() == b"datos"


@pytest.mark.skipif(os.name == "nt", reason="la simulación usa fcntl")
def test_atomic_output_publishes_on_windows_like_fsync(tmp_path, monkeypatch):
    calls = _windows_like_fsync(monkeypatch)
    target = tmp_path / "libros.xlsx"
    with common.atomic_output(target) as temporary:
        temporary.write_bytes(b"contenido")
    assert target.read_bytes() == b"contenido" and calls
    assert [p.name for p in tmp_path.iterdir()] == ["libros.xlsx"]
