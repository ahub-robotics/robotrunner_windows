"""Arranca la interfaz web: ``.venv/bin/python -m webapp [--port 8765] [--open]``."""
import argparse
import os
import sys
import webbrowser
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description="Interfaz web local del motor RPA")
    parser.add_argument("--port", type=int, default=int(os.environ.get("RPA_WEB_PORT", 8765)))
    parser.add_argument("--open", action="store_true", help="abrir el navegador al arrancar")
    args = parser.parse_args()
    os.chdir(Path(__file__).resolve().parent.parent)
    import uvicorn
    url = f"http://127.0.0.1:{args.port}"
    print(f"RPA Agent · interfaz web en {url}", file=sys.stderr)
    if args.open:
        webbrowser.open(url)
    # Solo 127.0.0.1: la web no tiene usuarios y no debe verse desde la red.
    uvicorn.run("webapp.server:app", host="127.0.0.1", port=args.port, log_level="warning",
                timeout_graceful_shutdown=3)  # un servidor viejo no puede quedarse vivo con su cola


if __name__ == "__main__":
    main()
