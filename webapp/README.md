# Interfaz web local (estudio RPA)

Versión real del diseño "chat" aprobado: pides un proceso en el chat, el planificador genera el plan,
se dibuja como flujograma (condiciones, ramas, bucles, validaciones), lo ejecutas y ves el progreso
en vivo; las validaciones humanas se responden desde la web.

## Arrancar

    .venv/bin/python -m webapp --open        # http://127.0.0.1:8765
    # o doble clic en scripts/web.command

Solo escucha en 127.0.0.1 (sin usuarios: no exponer a la red).

## Arquitectura

    navegador ──HTTP/WebSocket──► webapp/server.py (FastAPI)
                                    │  cola FIFO, 1 trabajador a la vez (Chrome 9223, escritorio y cuentas compartidos)
                                    ▼
                                  python -m webapp.worker <job> plan|run|resume   (proceso aparte)
                                    │  main.build_config() + recon + planner / WorkflowExecutor + HumanGateway
                                    ▼
                                  runs/<run_id>/  (events.jsonl, execution.log, cost.jsonl, human_requests.json)

- Robots creados en la web: `.rpa/web/jobs/<id>/` (job.json del servidor; state.json, plan.json,
  plan_meta.json, result.json y worker.log del trabajador). Si el servidor se reinicia, el trabajador sigue.
- El WebSocket `/ws/jobs/<id>` envía cambios de estado, eventos del motor (sin MODEL_*/TRACEBACK) y el registro.
- Validación humana: canal `web` (worker.WebChannel). Las tareas con canal `terminal`, o sin canal disponible,
  se piden en la web; las de `mail` y `robot_console` siguen por su canal y aparecen en el historial.
  La respuesta se escribe en `runs/<run>/web_answers.jsonl` y el trabajador la valida con `parse_response`.
- Chat: el primer mensaje es la petición; los siguientes se añaden como "Indicaciones adicionales" y se replanifica.
- Recetas: igual que main.py (se guarda el plan de una ejecución completada; la misma petición la reutiliza).
- Detener: bandera `abort`, el motor para entre tareas (no deshace efectos externos). `/kill` corta en seco.
- "Reintentar donde falló" reabre la misma carpeta de ejecución (checkpoints) y llama a `executor.retry()`.

## API

GET/POST `/api/jobs`, GET `/api/jobs/{id}`, POST `/api/jobs/{id}/messages|run|resume|stop|kill`,
GET `/api/jobs/{id}/events|log`, GET `/api/validations`, POST `/api/validations/{run}/{token}`,
GET `/api/recipes`, POST `/api/recipes/{key}/use`. Documentación interactiva en `/api/docs`.

Tests: `tests/test_webapp.py`.
