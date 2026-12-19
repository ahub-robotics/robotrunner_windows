#!/bin/zsh
# Doble clic: arranca la interfaz web del motor RPA y la abre en el navegador.
cd "$(dirname "$0")/.." && exec .venv/bin/python -m webapp --open
