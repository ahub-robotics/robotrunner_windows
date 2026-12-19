# Configuración de los modelos y recuperación HTTP

`main.py` configura cada rol en `config["configurable"]["models"]`. El planner,
browser, Excel y captcha_solver reciben sus propias opciones. Los valores omitidos se resuelven
en `agents/utils/model_config.py`; el cliente compartido no se modifica entre
invocaciones.

```python
"browser": {
    "model": "openai/gpt-6-luna",
    "temperature": 0.6,
    "parallel_tool_calls": False,
    "timeout_seconds": 120,
    "max_retries": 2,
    "retry_backoff_seconds": 1,
    "max_screenshots": 2,
}
```

## Opciones

| Campo | Predeterminado | Significado |
| --- | --- | --- |
| `timeout_seconds` | 120 | Timeout del cliente HTTP, convertido a milisegundos para OpenRouter. Admite 0,001–3600 segundos. |
| `max_retries` | 2 | Reintentos adicionales de una petición al modelo: 2 permite hasta 3 intentos; 0 permite uno. Admite enteros 0–5. |
| `retry_backoff_seconds` | 1 | Espera inicial entre intentos, duplicada después de cada fallo y limitada a 60 segundos. Admite 0–60. |
| `max_screenshots` | 2 | Browser y captcha_solver: número de capturas recientes con imagen enviadas al modelo. Admite enteros 0–100. |

El timeout HTTP limita la espera de operaciones de conexión, lectura, escritura y
pool. No es un plazo total para toda la tarea ni para una transferencia que siga
entregando datos. El timeout de los comandos de Vercel en `BrowserExecutor` es
independiente. El límite de recursión de LangGraph tampoco cambia.

## Reintentos observables

`AgentModelConfigMiddleware` aplica `timeout_ms` y `retries=None` a cada petición
del SDK. Esto desactiva sus reintentos internos, incluso si el cliente inyectado
tenía otra política. La recuperación se realiza alrededor de la llamada al modelo,
conservando la misma petición y todos los resultados anteriores de herramientas.
No se vuelve a ejecutar el grafo, la tarea ni las acciones del navegador o Excel.

Se reintentan excepciones de timeout/red de HTTPX y respuestas HTTP 429, 500, 502,
503 y 504. Los errores de validación, las cancelaciones y los demás estados no se
reintentan. Se respeta `Retry-After`/`retry-after-ms`; si el servidor exige más de
60 segundos, se devuelve el error original en vez de reintentar antes de tiempo.
Al agotar intentos se propaga la excepción original y el motor detiene la tarea.

Cada intento produce sus callbacks habituales de LangChain. En `cost.jsonl` los
fallos sin respuesta mantienen `cost_usd=null`; no se supone que el proveedor los
haya cobrado ni que hayan sido gratuitos. Los intentos cuentan como llamadas LLM.
Los eventos informativos `MODEL_HTTP_START`, `MODEL_HTTP_RETRY`, `MODEL_HTTP_END`
y `MODEL_HTTP_ERROR` no suman costes adicionales.

`execution.log` y `events.jsonl` conservan todos esos eventos. La consola muestra
los reintentos como advertencias, por ejemplo:

```text
[REINTENTO] proveedor/modelo · HTTP 2/3 en 1 s · ReadTimeout
            Tarea: preparar_busqueda · Agente: browser · Intento: 1
```

`http_attempt` identifica el intento de transporte; `attempt` sigue identificando
el intento de la tarea. `request_id` correlaciona los intentos de una misma llamada
lógica. La telemetría HTTP excluye cuerpos, cabeceras, prompts e imágenes.

## Historial visual

Antes de invocar el modelo de browser o captcha_solver, las imágenes de `browser_screenshot`
anteriores a las últimas N capturas exitosas se sustituyen por un aviso de omisión.
Se conserva el texto, las rutas, los IDs de llamadas y respuestas y su orden. El
modelo puede pedir una captura actual si necesita volver a verificar el estado.

La modificación afecta únicamente al contexto enviado: los mensajes originales
siguen completos en el estado del agente. No se recortan imágenes del usuario ni
de otras herramientas. Con `max_screenshots=0` se omiten todas las imágenes de
capturas exitosas. No se ejecuta otro modelo para resumirlas; el resto del texto
del historial puede seguir creciendo.

## Validación offline

`tests/test_model_transport_integration.py` usa el SDK OpenRouter instalado con un
transporte HTTP simulado. Comprueba los timeouts efectivos, ausencia de reintentos
internos, recuperación sin repetir herramientas, contabilidad de intentos y
reducción visual sin modificar el estado, tanto en modo síncrono como asíncrono.
No requiere credenciales reales, red ni navegador.

## Presupuesto de ajustes del navegador

`main.py` también propaga estas opciones al agente browser, por separado de las
opciones HTTP y del modelo:

```python
config = {
    "configurable": {
        "browser_progress": {
            "max_manual_adjustments": 12,
            "max_stagnant_adjustments": 3,
        },
    },
}
```

Un arrastre completo (pulsar, mover y soltar) cuenta como un ajuste. También
cuentan las teclas de rango dentro de un episodio de ajuste y las llamadas a
`browser_adjust_range`, salvo las que verifican que ya se estaba en el objetivo
sin enviar teclas. Las observaciones, los clics ordinarios, la navegación y los
lotes de enlaces no consumen este presupuesto.

`max_manual_adjustments` admite enteros de 1 a 1000; `max_stagnant_adjustments`,
de 1 a 100. Se avisa al modelo cuando queda un intento. Al alcanzar el máximo
de ajustes, se bloquean nuevas acciones de ajuste antes de ejecutarlas y se
permiten hasta tres respuestas adicionales del modelo para observar y devolver
el resultado final. La falta de progreso repetida detiene la tarea de inmediato.
`BrowserProgressError` se propaga al motor, que no ejecuta la tarea siguiente;
no se reintenta como un fallo HTTP. Cada
encargo del navegador dispone de su propio presupuesto, sin contadores globales.
Un arrastre tiene además un máximo de 40 movimientos; al alcanzarlo se permite
soltar el botón antes de verificar el resultado.

La falta de progreso se comprueba mediante valores de controles o errores
explícitos repetidos. También puede comprobarse con la URL cuando cambios
anteriores han demostrado que refleja los ajustes. Una URL estable por sí sola
no demuestra que un formulario esté atascado; si hay valores del control, estos
tienen prioridad. Las capturas no se comparan automáticamente.

Este límite evita agotar los pasos del grafo repitiendo ajustes; no demuestra
que los filtros de negocio se hayan aplicado. Los planes nuevos pueden usar un
prefiltro que incluya todos los candidatos y validar el criterio exacto por
registro antes de guardarlo. Los planes ya guardados conservan sus instrucciones
y deben regenerarse para incorporar esa estrategia.

`tests/test_browser_progress_workflow.py` verifica el aviso, el bloqueo del flujo
y el aislamiento entre tareas usando el grafo y el middleware reales con un SDK
offline, tanto en modo síncrono como asíncrono.

## Recuperación de la recogida de URLs

El presupuesto de extracción se configura en `config["configurable"]["browser_collection"]`
y se propaga únicamente al especialista browser desde `main.py`:

```python
"browser_collection": {
    "max_stagnant_rounds": 3,
    "max_actions_without_progress": 18,
    "max_recovery_actions": 6,
}
```

Con estos valores, tras la primera lectura válida, tres lecturas de enlaces sin
avance o dieciocho llamadas a herramientas del navegador sin progreso activan
un aviso de recuperación. Quedan seis acciones para comprobar
el final, la carga o el contenedor de scroll y recuperar progreso. Si se consume
la última acción sin recuperar progreso, se bloquean las herramientas y se permite una única
respuesta final: la referencia respaldada por las observaciones y cobertura
completa, o `__rpa_failure__` si no se pudo verificar el final. Intentar continuar
con más herramientas o respuestas provoca `BrowserCollectionProgressError`.
Las capturas, búsquedas de footer y lecturas sin novedades consumen ese presupuesto;
las URLs nuevas y la cobertura pendiente que avance lo reinician. Cambiar el ID
de colección o repetir la misma comprobación no concede intentos ilimitados.

La comprobación opcional `browser_check_collection_end` observa mediante Vercel, sin
navegar ni desplazar, el estado de carga, la continuación, el contenedor de scroll
y la estabilidad del listado. Su cierre por estabilidad usa `settle_ms>=2000`
(por defecto `2000`): una comprobación inicial estable al fondo y dos ciclos
adicionales de scroll hacia abajo sobre el contenedor correcto seguido de otra
comprobación. Requiere el mismo documento, snapshot, geometría y criterios,
cobertura completa y ausencia de carga activa o continuación habilitada; no requiere un marcador
explícito ni una observación previa del botón. Las comprobaciones sin scroll
intermedio no suman ciclos. Cambios de URLs, contexto, carga o estado del fondo,
o fallos de comprobación/scroll reinician el recuento. Si cambia el snapshot, se
recoge antes de establecer una nueva observación inicial. La herramienta informa
`stable_bottom_cycles_completed` y `stable_bottom_cycles_required=2`.

`site_exhausted=true` significa final confirmado por la herramienta;
`false`, continuación habilitada; y `null`, resultado inconcluso. El
`recovery_action` concreta el siguiente paso: completar un lote, esperar la
carga, identificar el contenedor o realizar otro ciclo de scroll y comprobación.
Un marcador explícito visible o una continuación visible y deshabilitada pueden
aportar evidencia sin esa secuencia. Estas condiciones no son un trámite
obligatorio del agente: `ready_to_finalize=false` no veta una referencia apoyada
en otras observaciones actuales de la página. El wrapper valida la cobertura
completa y permite evidencia textual sin certificado de esta herramienta.
Un footer, un recuento estable o agotar el presupuesto por sí solos no equivalen
a una colección completa.

El motor guarda cada lote validado en
`runs/<run>/artifacts/collections/<collection_id>.json`, de forma atómica y fuera
del contexto del modelo. Es una copia de progreso, marcada `observed_partial` y
`site_exhausted=false`; no activa tareas siguientes ni se importa automáticamente
al reintentar. Los archivos conservan las URLs aunque se detenga el agente. La
referencia completada sigue entregando el array nativo al bucle transaccional.
