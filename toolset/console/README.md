# ConsoleAgent y toolset de Robot Console

Especialista `console` que conecta el sistema RPA con **Robot Console** (orquestador iBott) y
reproduce las funciones de la librería [robot-manager](https://github.com/ahub-robotics/robot-manager).
Sigue el mismo modelo de archivos que los demás agentes:

| Archivo | Función |
| --- | --- |
| `client.py` | `ConsoleClient`: HTTP con token, reintentos solo en operaciones idempotentes, errores con `code`, `delivery`, `next` |
| `executor.py` | `ConsoleExecutor`: herramientas `console_*`, diario local, efectos entregados |
| `launch.py` | `apply_launch_arguments(sys.argv)`: lee el dict con el que el runner de la consola lanza el robot |
| `../secret_refs.py` | Referencias `secret:...` compartidas por todos los agentes |
| `agents/ConsoleAgent.py` | Agente LangChain, `console_task`, registro `console` |
| `prompts/console_prompts.py` | Instrucciones del agente |
| `tests/test_console_agent.py` | Pruebas contra una consola simulada (API real v2) |

## Equivalencias con robot-manager

| robot-manager | Agente `console` |
| --- | --- |
| `OrchestratorAPI(url, token, RobotId, ExecutionId, params)` | variables `ROBOT_CONSOLE_*`, `configurable.console`, `apply_launch_arguments`; `console_status` |
| `Log.log/debug/trace/system_exception/business_exception` | `console_log` (niveles), `console_report_exception` |
| `RobotBaseException` (traza + `[Execution Failed]`) | `console_report_exception(kind="system", execution_failed=true)` |
| `Bot.create_queue` | `console_create_queue` (reutiliza la cola del mismo nombre) |
| `Bot.find_queue_by_id` / `find_queues_by_name` | `console_get_queue`, `console_find_queues` |
| `Queue.create_item` | `console_add_items` (lote, `unique_by` sin duplicados) |
| `Queue.get_next_item` + `set_retry_times` | `console_take_items(max_items, retry_failed_times)` |
| `Item.set_item_as_working/ok/fail/pending` | `console_set_item_status` (con motivo → log de negocio) |
| `Asset.get_assets / get_asset_by_name / get_asset_by_id` | `console_list_assets`, `console_get_asset` |
| `Bot.save_file_from_console` | `console_get_params`, `console_save_param_file` |
| runner `set_status` | `console_set_execution_status` |
| API de robots (formulario de parámetros) | `console_list_robots`, `console_get_robot` |
| `RobotFlow`, nodos Start/Operation/Condition/End | Plan del planificador: `SimpleTask`, `ConditionalTask`, `LoopTask` |
| `RobotException.retry / restart / go_to_node / skip / stop` | Motor: `task_max_retries`, `transaction_max_retries`, ramas condicionales, `__rpa_failure__` |
| `System.Wait / KillProcess / Invoke / get_OS / id_generator` | Agente `system` |

## Configuración

```bash
# .env (o variables del proceso)
ROBOT_CONSOLE_URL="https://mi-consola"
ROBOT_CONSOLE_TOKEN="..."            # IBOTT_URL / IBOTT_TOKEN también valen
ROBOT_CONSOLE_ROBOT_ID="K96YP389NFLF" # opcional: robot por defecto para crear colas
ROBOT_CONSOLE_EXECUTION_ID="..."      # lo pone la consola al lanzar el robot
.venv/bin/python -m agents.ConsoleAgent --status
```

`configurable.console` admite `url`, `token_ref` (`env:NOMBRE`, `keyring:...`, `secret:...`; nunca el
token), `robot_id`, `execution_id`, `params`, `timeout_seconds`, `max_retries`, `files_dir`, `state_dir`
y `secret_asset_types`. Cuando la consola lanza `main.py` con su dict de arranque, `main()` lo
exporta a esas variables antes de planificar.

## Reglas deterministas

- **Secretos**: una credencial devuelve `username` y `password_ref` (`secret:console/<asset>.password`).
  browser, desktop y system sustituyen la referencia al ejecutar y tachan el valor en sus salidas;
  el modelo, el plan y los registros solo ven la referencia.
- **Reintentos**: GET/PUT se reintentan ante red, 429 y 5xx. Crear colas o items no se repite a ciegas:
  si la entrega queda incierta el error trae `delivery: "uncertain"` y los índices no intentados.
- **Efectos**: crear colas, añadir items y reservar items quedan anotados; si la tarea falla después,
  `__rpa_failure__` lleva `external_effect: true` y el motor no la repite a ciegas.
- **Formato de items**: la consola guarda `{"CAMPO": [valores]}` como texto. El agente envía cualquier
  objeto y lo devuelve con un valor por campo (o lista si hay varios).
- **Diario local** (`.rpa/console/journal.json`): colas e items creados o tocados por el agente. Se usa
  para reutilizar colas y como respaldo, marcado con `warnings`, cuando la consola no deja listar.

## Estado de la API de la consola

Desde la v169 de producción (10-dic-2026) responden todos los listados: `/api/queues/` (filtros
`QueueName`, `QueueId`), `/api/items/`, `/api/executions/`, `/api/logs/` y `/api/machines/`. El agente
busca y reutiliza colas en la consola y lee los items de ella; el diario local solo se usa si un
listado falla, y entonces la respuesta lo avisa en `warnings`.
