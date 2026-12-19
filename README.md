# RPA AGENT

Motor RPA multiagente (LangChain/LangGraph sobre OpenRouter): un planificador convierte una petición en
lenguaje natural en un plan de tareas y lo ejecutan agentes especialistas (browser, scraper, excel,
document, system, desktop, transform, console, mail, cloud, messaging, database). Documentación en `docs/`.

## Ejecutar en local

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python main.py              # petición de ejemplo de main.py
python -m webapp                      # interfaz web en http://127.0.0.1:8765
```

Los secretos van en `.env` (nunca en el repo).

## Ejecutar desde Robot Console (Robot Runner)

1. Da de alta este repo como robot en Robot Console y añade el parámetro **`request`** con la petición
   en lenguaje natural del proceso. Si ya hay una receta validada para esa petición, se ejecuta sin
   reconocimiento ni planificador.
2. Robot Runner clona el repo, instala `requirements.txt` y lanza
   `python main.py "{'RobotId': ..., 'ExecutionId': ..., 'url': ..., 'token': ..., 'params': {...}}"`.
3. Al detectar ese argumento, `main.py`:
   - carga los secretos de la máquina desde `RPA_ENV_FILE` o `~/Robot/rpa-agent.env`
     (OpenRouter, correo, conexiones...) sin pisar variables ya definidas;
   - trabaja en la carpeta del robot (`runs/`, `outputs/` y `.rpa/` quedan junto al código);
   - escribe la salida en UTF-8 (en Windows la tubería no admite acentos ni emojis);
   - manda las validaciones humanas a una cola de Robot Console en lugar de a la terminal;
   - no abre el depurador interactivo y termina con código 1 si la ejecución falla, se bloquea
     o queda esperando, para que la consola la marque como fallida.

### Requisitos de la máquina (Windows)

Python 3.12 o superior (`py`), Git, Google Chrome, agent-browser y agent-desktop (Windows 10 1809+ /
Windows Server), y una sesión de escritorio iniciada para Chrome y las apps de escritorio.
