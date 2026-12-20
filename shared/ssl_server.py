"""TLS helpers shared by the console and Windows-service entry points."""
from __future__ import annotations

from pathlib import Path
from typing import Optional, Tuple


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def find_ssl_files() -> Optional[Tuple[Path, Path]]:
    """Return the configured certificate/key pair, preferring user config."""
    candidates = (
        Path.home() / "Robot" / "ssl",
        PROJECT_ROOT / "ssl",
    )
    for folder in candidates:
        certificate = folder / "cert.pem"
        private_key = folder / "key.pem"
        if certificate.is_file() and private_key.is_file():
            return certificate, private_key
    return None


def create_https_server(application, *, host: str, port: int, threads: int = 4):
    """Create a stoppable WSGI server whose listening socket uses TLS."""
    from werkzeug.serving import make_server

    ssl_files = find_ssl_files()
    if ssl_files is None:
        raise RuntimeError(
            "SSL is enabled but cert.pem/key.pem were not found in "
            "%USERPROFILE%\\Robot\\ssl or the repository ssl directory"
        )
    certificate, private_key = ssl_files
    server = make_server(
        host,
        int(port),
        application,
        threaded=threads > 1,
        ssl_context=(str(certificate), str(private_key)),
    )
    return server, certificate, private_key
