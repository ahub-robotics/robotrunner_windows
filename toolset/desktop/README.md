# DesktopAgent y toolset de escritorio

Especialista RPA para aplicaciones nativas (ERP, app de Excel, utilidades del sistema) y
diálogos del sistema operativo o del propio navegador (guardar/abrir archivo, permisos,
alertas). Se apoya en [agent-desktop](https://github.com/vercel-labs/agent-desktop) 1.4.x,
hermano de agent-browser: lee el árbol de accesibilidad del SO (AX en macOS, UI Automation
en Windows, AT-SPI en Linux) y actúa sobre refs, sin capturas ni coordenadas.

Sigue el mismo modelo de archivos que `toolset/browser`:

| Archivo | Función |
| --- | --- |
| `catalog.py` | `Spec` + `register(grupo, entradas, effect=, headed=)` |
| `tools/*.py` | Un módulo por sección de la documentación de agent-desktop |
| `executor.py` | `DesktopExecutor`: CLI por argv, reglas deterministas, `get_toolset()` |
| `output.py` | Proyección compacta del sobre JSON (snapshot/find en texto, errores con `next`) |
| `agents/DesktopAgent.py` | Agente LangChain, `desktop_task`, registro `desktop` |
| `prompts/desktop_prompts.py` | Instrucciones del agente |

## Requisitos

```bash
brew install agent-desktop       # o npm install -g agent-desktop
agent-desktop permissions        # en macOS: Accesibilidad para la app que lanza el robot
agent-desktop permissions --guide
.venv/bin/python -m agents.DesktopAgent --status
```

El permiso de Accesibilidad pertenece a la app que lanza el proceso (Terminal, la app de
Claude, el IDE...). Screen Recording solo hace falta para `desktop_screenshot`.

## Reglas deterministas

- **Headless siempre** salvo `configurable.desktop.allow_headed=true`: no mueve el ratón ni
  roba el foco. Las herramientas que exigen entrada física (`hover`, `drag`, `focus`,
  `focus_window`, portapapeles de escritura...) no se exponen al modelo sin esa opción.
- **Texto por stdin**: `type`, `set_value` y `clipboard_set` nunca ponen el texto en argv.
- **Efectos**: cada herramienta declara `observe`, `idempotent` o `effect`. Una acción `effect`
  cuya entrega quedó incierta no puede repetirse idéntica sin observar antes (`OBSERVE_FIRST`).
  Si la tarea falla tras entregar alguna acción `effect`, el agente añade
  `external_effect: true` y `evidence.desktop_actions` a `__rpa_failure__`, y el motor no la
  reintenta a ciegas.
- **Errores**: se conservan `code`, `delivery` y `retry` del CLI y se añade `next`, una
  indicación fija por código (tabla de *Errors and recovery*).
- **Estado propio**: `AGENT_DESKTOP_HOME=.rpa/agent-desktop` (privado, 0700); se ignoran
  `AGENT_DESKTOP_SESSION`/`AGENT_DESKTOP_AGENT_ID` heredados.

## Ahorro de tokens

- `snapshot` siempre con `--compact` y, salvo `text_nodes=true`, `-i`. Se devuelve como líneas
  `rol "nombre" =valor [estados] eN` bajo una cabecera con el `snapshot_id`; los contenedores
  anónimos se aplanan y se descartan `available_actions`, `native_id` y `bounds`.
- `find` limita a 20 coincidencias por defecto.
- Las acciones admiten `wait_for`/`wait_for_gone` para actuar y verificar en una llamada; la
  respuesta solo informa de la coincidencia, no del árbol.
- Grupos por defecto: System, Apps & windows, Observation, Interaction, Keyboard, Mouse, Wait.
  Windows, Capture, Clipboard y Notifications se activan con `configurable.desktop.groups`.

## Configuración

```python
config = {"configurable": {
    "models": {"desktop": {"temperature": 0.0}},
    "desktop": {"timeout": 60, "allow_headed": False, "max_output": 12000,
                "groups": ["System", "Apps & windows", "Observation", "Interaction", "Wait"]},
}}
```

## Pruebas

`tests/test_desktop_toolset.py` usa un `agent-desktop` simulado: no abre apps ni necesita
permisos.
