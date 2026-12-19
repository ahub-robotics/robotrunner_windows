# Tracking de coste y tokens

Medicion del coste en USD, tokens y duracion de cada ejecucion del agente.

La configuración actual por agente y los reintentos HTTP observables están
documentados en [MODEL_RUNTIME.md](MODEL_RUNTIME.md). Cada intento de recuperación
pasa por los callbacks del modelo y cuenta como llamada LLM; si falla sin respuesta,
su coste permanece desconocido. Los eventos de diagnóstico HTTP no añaden cargos.

## Componentes

| Fichero | Rol |
|---|---|
| `cost.py` | `CostTracker`: acumula, reparte coste entre herramientas y persiste en JSONL |
| `logger.py` | `AgentLogger`: callback de LangChain que extrae los datos y llama al tracker |
| `Agent.py` | Crea el logger, lo engancha como `callbacks` e imprime el resumen final |
| `logs/cost.jsonl` | Historial append-only de todos los eventos de coste |
| `logs/agent.log` | Log legible por linea (LLM START/END, TOOL START/END/ERROR) |

## De donde sale el coste en USD

El importe **no es una estimacion**: es el coste real que devuelve OpenRouter en la
respuesta del modelo, disponible en `message.response_metadata["cost"]` (float en USD).
Si el modelo no devuelve coste, `cost_usd` queda a `None`, se contabiliza como `0.0`
y se incrementa el contador `calls_without_cost`.

Los tokens vienen de `message.usage_metadata` (`input_tokens` / `output_tokens`) y el
nombre del modelo de `response_metadata["model_name"]` con fallback a
`response.llm_output["model_name"]`.

## Coste por herramienta (semantica)

Las herramientas no tienen precio propio. A cada herramienta se le atribuye **la parte
exacta en USD de la llamada al LLM que la ordeno**, dividida entre el numero de
herramientas solicitadas en esa llamada:

```
coste_herramienta = coste_llm_de_la_llamada / nº_herramientas_solicitadas
```

El reparto es de **cuota fija e independiente del orden**: dos herramientas pedidas en
la misma llamada reciben la misma parte, aunque se ejecuten en paralelo o en orden
inverso. El pool se abre al terminar la llamada al LLM (`record_llm`) y cada
herramienta reserva su cuota al arrancar (`claim_tool_cost`).

Esto **no** es el coste de reinyectar el resultado de la herramienta en el contexto
siguiente. Ese coste real solo se conoce en la llamada LLM posterior, y ya va
registrado como `kind:"llm"`. El total de la ejecucion no se duplica: la suma de
`attributed_cost_usd` + `unattributed_cost_usd` siempre es igual a `cost_usd`.

Los `output_tokens_est` de las herramientas son una **heuristica** (`caracteres / 4`),
no tokens reales: son una medida de volumen de datos devueltos, no un conteo de tokens
del modelo.

## Formato del JSONL (`logs/cost.jsonl`)

Un objeto JSON por linea, append-only. Campo `ts` con timestamp ISO-8601 UTC.

### Registro `kind: "llm"` (una llamada al modelo)

```json
{
  "ts": "2026-11-11T09:41:22.318+00:00",
  "kind": "llm",
  "execution": 1,
  "step": 3,
  "run_id": "1f2e...-...",
  "model": "openai/gpt-6-luna",
  "cost_usd": 0.001234,
  "input_tokens": 4210,
  "output_tokens": 187,
  "duration_s": 2.41,
  "tools": ["browser_navigate", "browser_click"]
}
```

- `execution`: numero de ejecucion del agente (1, 2, 3...).
- `step`: numero de llamada al LLM dentro de la ejecucion.

### Registro `kind: "tool"` (una ejecucion de herramienta)

```json
{
  "ts": "2026-11-11T09:41:25.902+00:00",
  "kind": "tool",
  "execution": 1,
  "step": 3,
  "name": "browser_navigate",
  "run_id": "1f2e...-...",
  "cost_usd": 0.000617,
  "duration_s": 3.58,
  "output_chars": 1820,
  "output_tokens_est": 455,
  "error": false
}
```

- `name`: nombre de la herramienta. En errores se recupera del mapa por `run_id`,
  porque LangChain no pasa el nombre a `on_tool_error`.
- `error`: `true` si la herramienta lanzo excepcion.

## Resumen por consola

Al terminar la ejecucion, `Agent.py` imprime el resumen (tambien disponible como
`agent_logger.summary()` con formato dict):

```
================ COST SUMMARY ================
executions           : 1
llm calls            : 7
tool calls           : 12 (errors: 0)
cost total           : $0.013428 USD
  attributed to tools: $0.011904 USD
  unattributed       : $0.001524 USD
tokens               : 28910 in / 1243 out
llm duration         : 18.42s
tool duration        : 41.07s
wall duration        : 62.11s
calls without cost   : 0
tool output          : 18234 chars (~4558 tokens est.)
--- by tool ---
browser_navigate                calls=4   cost=$0.002468  dur=12.30s (avg 3.07s)  out=8210 chars (~2052 tok est.)
browser_click                   calls=6   cost=$0.003702  dur=21.44s (avg 3.57s)  out=7402 chars (~1850 tok est.)
=============================================
```

Claves de `totals()`:

| Clave | Significado |
|---|---|
| `executions` | Ejecuciones del agente completadas |
| `llm_calls` / `tool_calls` | Numero de llamadas al modelo y de ejecuciones de herramienta |
| `tool_errors` | Herramientas que fallaron |
| `cost_usd` | Coste total en USD |
| `attributed_cost_usd` | Parte del coste ya atribuida a herramientas concretas |
| `unattributed_cost_usd` | Resto no atribuido (`cost_usd - attributed_cost_usd`) |
| `input_tokens` / `output_tokens` | Tokens reales reportados por el modelo |
| `duration_llm_s` / `duration_tool_s` | Tiempo acumulado en cada tipo de callback |
| `wall_duration_s` | Tiempo real total desde el inicio de la ejecucion |
| `calls_without_cost` | Llamadas sin `response_metadata["cost"]` |
| `tool_output_chars` / `tool_output_tokens_est` | Volumen de salida de las herramientas |

`by_tool()` devuelve por herramienta: `calls`, `errors`, `cost_usd`, `duration_s`,
`avg_duration_s`, `output_chars` y `output_tokens_est`, ordenado de mayor a menor coste.

## Consultar el historico

```bash
# ultimo evento
tail -1 logs/cost.jsonl

# coste total acumulado del historico
cat logs/cost.jsonl | python3 -c "
import json,sys
print(sum(json.loads(l).get('cost_usd',0) for l in sys.stdin))
"

# herramientas mas caras
cat logs/cost.jsonl | python3 -c "
import json,sys,collections
c=collections.Counter()
for l in sys.stdin:
    e=json.loads(l)
    if e.get('kind')=='tool':
        c[e['name']]+=e.get('cost_usd',0)
for name,cost in c.most_common():
    print(f'{name:<28} \${cost:.6f}')
"
```

## Notas de implementacion

- `CostTracker` no anade dependencias: solo `json`, `time`, `datetime` y `pathlib`.
- El tracker se puede inyectar en `AgentLogger(tracker=...)` para tests o para escribir
  en otro fichero con `CostTracker(jsonl_path=...)`.
- Si el grafo se invoca mas de una vez, cada invocacion numerada como ejecucion nueva
  (`EXECUTION START` / `EXECUTION END` en `logs/agent.log`).
