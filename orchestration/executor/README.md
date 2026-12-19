# Ejecución de planes

`WorkflowExecutor` ejecuta los planes y conserva su progreso, salidas y eventos.
En `main.py`, `config.configurable.execution.transaction_max_retries = 2` permite
dos reintentos adicionales: hasta tres intentos de la tarea que falla.
El valor debe ser un entero mayor o igual que cero, o `None`; se valida antes
de llamar al planificador.

## Fallos dentro de una transacción

La recuperación automática solo se aplica a una `SimpleTask` fallida dentro del
`body` de un bucle. Repite esa tarea y conserva las tareas anteriores completadas.
Al agotar los reintentos, descarta el resto de esa iteración y continúa con el
siguiente elemento. No revierte los efectos externos que haya producido una tarea.

- `transaction_max_retries=2`: un intento inicial y hasta dos reintentos.
- `transaction_max_retries=0`: descarta la iteración tras el primer fallo.
- `transaction_max_retries=None`: detiene la ejecución y conserva la recuperación manual.

Los fallos fuera del cuerpo transaccional, en la preparación o en
`get_transactions` siguen deteniendo la ejecución. Las esperas de intervención
humana también se mantienen. `failed_count` cuenta las iteraciones fallidas y
`processed_count` incluye tanto las completadas como las fallidas.

La API `ejecutar_plan(...)` acepta la misma opción. En el CLI:

```bash
python -m orchestration.executor.entry --plan plan.json --agentes proyecto:AGENTES --run --transaction-max-retries 2
```

Omitir `--transaction-max-retries` mantiene `None`. `--max-attempts` conserva su
función para los intentos de recuperación manual y no sustituye esta opción.
Los eventos `TASK_RETRY` e `ITERATION_SKIPPED` tienen nivel `WARNING`: la consola
y `execution.log` muestran `REINTENTO` o `DESCARTE`, la tarea y la causa, mientras
`events.jsonl` conserva el detalle estructurado.

Cada intento conserva su checkpoint y tiene un identificador de agente distinto;
el reintento recibe únicamente el diagnóstico del fallo anterior junto con las
mismas entradas. Al reabrir una ejecución, pasa la misma configuración: el contador
de intentos se recupera del checkpoint. Una ejecución que ya estaba en `failed`
con la política anterior permanece detenida hasta solicitar `retry` en el depurador;
cambiar la configuración no la relanza automáticamente.

## Corregir el contrato de la tarea fallida

Si el plan exige un tipo distinto al que produce la tarea anterior, prepara una
copia del plan con la corrección de `output_schema` y verifica los datos contra
ella. Conserva los datos y la evidencia originales. En una consola nueva:

```text
rpa> repair_schema "/ruta/plan.corregido.json"
rpa> retry
```

La reparación sólo admite una tarea simple actual en estado `failed` y cambios
en su `output_schema`. Revalida el plan y las salidas anteriores de esa tarea,
guarda backups y sincroniza el plan, su hash y el checkpoint. Conserva los
resultados, intentos y objetos del proceso, incluida la protección del navegador.
No ejecuta agentes ni reintenta por sí sola; `retry` consume el siguiente intento.
El cambio queda registrado bajo `schema_repairs` en la carpeta de ejecución.

Para una consola que ya estaba abierta antes de instalar este comando, usa el
traceback vivo para importar la reparación sin reiniciar Python:

```text
rpa> pm
(Pdb) !from orchestration.executor.schema_recovery import repair_from_debugger
(Pdb) !repair_from_debugger("tarea_fallida", "/ruta/plan.corregido.json", expected_run_id="run_id")
(Pdb) c
rpa> retry
```

El wrapper exige estar dentro de `DebugConsole.do_pm` y comprueba el `run_id`
cuando se proporciona. Editar únicamente `plan.json` no cambia el ejecutor vivo.
Reiniciar Python pierde la protección del navegador almacenada en memoria: un
checkpoint persistido no restaura ese estado externo.
