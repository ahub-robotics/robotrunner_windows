# Browser Tools — Referencia completa

LangChain toolset para [agent-browser](https://agent-browser.dev/commands).
Cada módulo de esta carpeta declara **un grupo** de la documentación mediante
`register(group, entries)`, y cada entrada es una herramienta con su descripción,
su plantilla de comando y su esquema de argumentos.

- Catálogo del CLI: **29** grupos de herramientas · **29** módulos
- **158** especificaciones de tool (153 en grupos reales + 5 alias)
- **153** nombres de tool únicos
- **137** tools no sensibles en el set completo · **16** sensibles

La integración Python añade **3 herramientas compuestas** al catálogo del CLI:
`browser_inspect_control`, `browser_adjust_range` y `browser_get_links`, en los
grupos locales `Controls` y `Extraction`. El set completo expuesto tiene
**140 tools no sensibles**, o **156** con las sensibles habilitadas; el código y
el ejecutable de Vercel no se modifican.

## Estructura del paquete

```
toolset/browser/
├── __init__.py          # importa el paquete tools (registra todo el catálogo)
├── catalog.py           # primitivas de registro: Spec, CATALOG, add, register
├── executor.py          # BrowserExecutor: adapter argv-only + schemas LangChain
├── output.py            # límites estructurales que conservan JSON y señalan omisiones
├── controls.py          # inspección y ajuste verificado mediante comandos CLI
├── control_inspection.js # inspección fija del DOM, sin JavaScript libre del modelo
├── links.py             # browser_get_links: lotes validados de URLs observadas
├── link_extraction.js   # lectura fija del DOM y shadow roots abiertos
├── screenshots.py       # captura CLI -> contenido multimodal para LangChain
└── tools/               # un módulo por grupo de la documentación
    ├── __init__.py      # importa los 29 módulos y aplica los alias
    └── <grupo>.py       # register("<Grupo>", [ ... ])
```

El registro vive en `catalog.py` para que `tools/` no dependa de `executor.py`:
así no hay import circular y `python -m toolset.browser.executor` no emite avisos.

## Uso

```python
from toolset.browser.executor import BrowserExecutor, get_toolset, get_toolsets

# Set curado por defecto (12 grupos, 77 tools; incluye Mouse, Controls y Extraction)
executor = BrowserExecutor()
tools = executor.tools

# Set completo: 140 tools (137 primitivas no sensibles + 3 compuestas)
tools = get_toolset(executor)

# Solo grupos concretos (los nombres son los de la documentación)
tools = get_toolset(executor, groups=["Core", "Get info", "Wait"])

# Tools sensibles habilitadas (156 tools al solicitar el set completo)
executor = BrowserExecutor(enable_sensitive=True)
tools = get_toolset(executor)

# Agrupado por grupo, en el orden del catálogo
for grupo, tools_del_grupo in get_toolsets(executor).items():
    print(grupo, len(tools_del_grupo))
```

## Controles y capturas en el agente

El timeout del modelo, sus reintentos HTTP y el número de capturas recientes que
recibe se configuran por agente desde `main.py`; véase
[configuración de modelos](../../docs/MODEL_RUNTIME.md). Es independiente del
timeout de los comandos de Vercel descritos aquí.

Las herramientas compuestas invocan el mismo Vercel Agent Browser mediante
`BrowserExecutor.run`. No abren otra conexión CDP ni necesitan modificar Vercel.

- `browser_inspect_control(selector, timeout_seconds=30)` inspecciona un objetivo
  observado: tipo real, valor actual, límites, paso, atributos ARIA, visibilidad,
  foco y contexto del documento principal y sus shadow roots abiertos. Rechaza
  selectores CSS ambiguos. Si varios componentes reutilizan el mismo ID, una
  referencia `@e` se contrasta con la geometría, el valor y los atributos del
  control original. La inspección conserva su ruta por los shadow roots y el
  ajuste vuelve a comprobar ese mismo componente. Una referencia sin identidad
  comprobable produce una inspección parcial, que no autoriza un ajuste.
  `in_viewport=false` identifica un control fuera de pantalla: usa
  `browser_scrollintoview` sobre su referencia y vuelve a inspeccionarlo.
  `context.blocking_modals` identifica los modales que bloquean; los diálogos ARIA
  ocultos o fuera de pantalla no se consideran activos. Un `dialog:modal` nativo
  conserva su bloqueo. Los rangos de altura cero solo se admiten con una pista
  nativa hermana visible, única y de la misma escala y geometría.
- `browser_adjust_range(selector, target_value, max_steps=40, timeout_seconds=30)`
  ajusta un `input[type=range]` nativo y comprueba su respuesta después de cada
  tecla. Rechaza objetivos fuera de límites, pasos incompatibles, controles
  bloqueados, pérdida de foco y ausencia de progreso. El máximo configurable es
  100 teclas y 60 segundos. `target_value` es el valor **interno** del control:
  no presupone una conversión a euros, kilómetros u otras unidades.
- `browser_screenshot` conserva sus argumentos y devuelve bloques de texto e
  imagen. LangChain puede transmitir la imagen al modelo si este admite visión.
  Una captura omitida por `if_changed` devuelve solo metadata. Las imágenes se
  limitan a 10 MiB y los logs omiten su base64.

`control_verified=true` confirma el valor del control; `application_verified`
permanece en `false`. El agente debe comprobar por separado las etiquetas de
filtros, la actualización del listado y los requisitos de la tarea.
Los sliders ARIA personalizados y los controles dentro de iframes no se anuncian
como compatibles con el ajuste compuesto; requieren otra interacción observada.
La inspección admite más de 200 raíces abiertas y conserva un presupuesto global
de 100.000 nodos. Los ajustes manuales repetidos tienen además un presupuesto por
encargo configurable desde `main.py`; véase
[presupuesto de ajustes](../../docs/MODEL_RUNTIME.md#presupuesto-de-ajustes-del-navegador).

Las secuencias compuestas y los comandos ordinarios comparten un bloqueo
reentrante por sesión dentro del proceso Python. El plazo de la operación limita
el timeout de sus comandos CLI. Esto no coordina otros procesos externos ni
revierte una acción que ya se haya enviado antes de un timeout.

Pruebas de integración locales, sin llamadas al modelo y con un perfil Chrome
temporal independiente:

```sh
RPA_RUN_BROWSER_CONTROLS_LIVE=1 .venv/bin/python -m pytest -o addopts='' tests/test_browser_controls_live.py -q
```

## Extracción de enlaces

El grupo `Extraction`, incluido por defecto, expone `browser_get_links` y
`browser_check_collection_end`. La primera recoge
en una llamada un lote de URLs absolutas HTTP(S), sin duplicados y en orden del
documento. Las URLs se guardan internamente; el modelo recibe un resumen de la
colección y de su paginación, sin el array completo. El primer lote no vacío de
cada colección incluye una muestra de hasta tres URLs para validar la selección;
los siguientes resúmenes no incluyen más muestras. El selector CSS debe haberse
observado y apuntar a los elementos `a`
del listado deseado, no a su contenedor ni a referencias `@e`. La herramienta
permite excluir recomendaciones y otros enlaces mediante ese selector.

| Argumento | Valor por defecto | Restricción |
| --- | --- | --- |
| `selector` | obligatorio | Selector CSS observado de enlaces, hasta 8192 caracteres |
| `offset` | `0` | Entero mayor o igual que cero |
| `limit` | `100` | Entero entre 1 y 200; puede devolver menos para respetar el presupuesto |
| `collection_id` | `None` | Omitir en la primera llamada; reutilizar el identificador devuelto en todos los lotes y cargas de la misma colección |
| `expected_snapshot_id` | `None` | Obligatorio cuando `offset > 0`; usar el `snapshot_id` del lote anterior |
| `timeout_seconds` | `30` | Mayor que cero y como máximo 60 segundos |

La lectura usa un script interno fijo mediante `BrowserExecutor.run(["eval", ...])`
de Vercel Agent Browser, bajo el mismo bloqueo de sesión. No expone JavaScript
libre al modelo ni requiere habilitar `browser_eval`. Recorre el documento
principal y sus shadow roots abiertos; no entra en iframes ni shadow roots
cerrados. No navega, cambia la página ni hace peticiones de red.

No hay un límite independiente de 200 shadow roots: cada componente anfitrión
ya cuenta en el máximo global de 100.000 elementos, sumando el documento y todas
las raíces abiertas. También se mantiene el tiempo límite de la operación. El
selector filtra los enlaces que se recogen, pero no reduce el área inspeccionada;
`limit` controla el lote devuelto, no el número de elementos recorridos. Si se
supera el máximo global, la herramienta devuelve un error con los recuentos de
inspección y no acepta una colección parcial.

La herramienta usa `response_format="content_and_artifact"`. El contenido visible
para el modelo tiene la forma `{"ok": true, "data": {...}}`; las URLs se conservan
en el artifact del mensaje de herramienta. Los campos principales del resumen
visible son:

| Campo de `data` | Significado |
| --- | --- |
| `collection_id` | Identificador opaco generado al empezar: `links-` seguido de 32 caracteres hexadecimales |
| `batch_count` | Número de URLs recogidas en este lote |
| `added_count` | Número de URLs nuevas incorporadas a la colección por este lote |
| `collected_count` | Total de URLs únicas acumuladas en la colección |
| `sample_urls`, `sample_count` | Hasta tres URLs y su recuento, solo en el primer lote no vacío de cada colección, para revisar la selección |
| `matched_count`, `anchor_count`, `skipped_count` | Coincidencias del selector, enlaces `a` y enlaces descartados por no ser URLs HTTP(S) utilizables |
| `total_unique` | Número de URLs únicas válidas en el DOM actualmente cargado |
| `offset`, `next_offset`, `has_more` | Posición y continuación dentro de esa colección del DOM |
| `snapshot_complete`, `snapshot_covered_count`, `next_unread_offset` | Cobertura acumulada del snapshot, incluyendo lotes anteriores; el siguiente offset aún pendiente, o null |
| `collection_complete` | Todas las observaciones están cubiertas o sustituidas con seguridad; no acredita fin del sitio |
| `snapshot_id` | Identificador del contenido del DOM, el selector y su contexto para detectar cambios entre lotes; distinto de `collection_id` |
| `page_url`, `base_uri` | Contexto de resolución de los enlaces |
| `scope` | `main_document_and_open_shadow_roots` |
| `inspection_complete` | `true` si se pudo inspeccionar todo ese ámbito |
| `site_exhausted` | Siempre `null`: esta lectura no acredita el final del sitio |

Se conservan las consultas y fragmentos de las URLs válidas. Se descartan `href`
vacíos, referencias solo a un fragmento, protocolos ajenos a HTTP(S) y URLs con
credenciales. Los límites de inspección o presupuesto que impiden obtener un lote
íntegro producen `ok=false`, `error_type` y `error`; no se recortan URLs.

Para recopilar un listado incremental:

1. Leer desde `offset=0` con un selector observado, sin `collection_id`. Conservar
   el identificador que devuelve la herramienta y enviarlo en cada llamada
   posterior de esa colección. El runtime acumula las URLs sin duplicados;
   el modelo sigue el progreso mediante los recuentos del resumen. Revisar la
   muestra del primer lote no vacío contra el listado observado y el alcance
   solicitado antes de continuar. Si el selector apunta al listado o ámbito
   equivocado, corregirlo y empezar otra colección desde cero sin `collection_id`;
   no reutilizar el identificador de la colección incorrecta. Las URLs de la
   muestra no acreditan por sí solas los filtros de negocio: estos se verifican
   en la página renderizada.
2. Mientras `snapshot_complete=false`, usar `next_unread_offset`, el mismo `collection_id` y el
   `snapshot_id` devuelto como `expected_snapshot_id`. Un error `SnapshotChanged`
   exige reiniciar en cero sin el snapshot anterior y conservar `collection_id`.
3. Cuando `snapshot_complete=true`, todos los lotes del DOM actual se han leído,
   incluso si una relectura del primer lote vuelve a devolver `has_more=true`.
   Comprobar si hay más resultados mediante las observaciones de la página,
   scroll o un control observado de carga o paginación, y esperar una señal
   concreta de progreso. `browser_check_collection_end` es una ayuda opcional
   para observar la carga, continuación y contenedor de scroll.
4. Tras cada carga o navegación, volver a `offset=0` sin reutilizar el snapshot
   anterior, pero con el mismo `collection_id`. El runtime conserva la unión
   ordenada de URLs de todas las cargas, incluso cuando un listado virtualizado
   retira elementos anteriores del DOM.
5. Declarar la recopilación completa cuando `snapshot_complete=true`,
   `collection_complete=true` y las observaciones actuales de la página acrediten
   el final del recorrido solicitado. No se exige llamar a
   `browser_check_collection_end` ni obtener `ready_to_finalize=true`. Un footer,
   la mera ausencia de un control, un lote vacío o `has_more=false` por sí solos
   no demuestran ese final. El modelo devuelve únicamente la siguiente referencia, con el
   identificador real y evidencia concreta del final observado:

   ```json
   {"__rpa_collection__":{"collection_id":"<identificador devuelto>","complete":true,"evidence":"La última página terminó de cargar y el control Siguiente está deshabilitado."}}
   ```

El wrapper del agente browser resuelve esa referencia y entrega directamente
el array nativo de URLs al motor, fuera del modelo. El contrato de la tarea
`output_type='array'` y su consumo por el bucle transaccional permanecen iguales.
Después de la primera continuación del modelo que recibe la muestra, el
middleware la elimina de los mensajes anteriores para no reenviarla en las
siguientes llamadas. El modelo no debe leer los artifacts ni reconstruir o
redactar el array, ni repetir la muestra en su respuesta. Ante
un bloqueo real debe usar `__rpa_failure__`, que tiene prioridad sobre la
referencia de finalización.

Si se utiliza `browser_check_collection_end`, puede confirmar el final por
estabilidad al fondo sin exigir un marcador explícito ni haber observado antes
un botón habilitado. Esta vía usa `settle_ms>=2000` (valor por defecto: `2000`),
cobertura completa y el contenedor real del listado. Tras una comprobación
inicial estable al fondo, exige dos ciclos adicionales: `browser_scroll` hacia
abajo con píxeles positivos sobre ese contenedor y otra comprobación. Deben
mantenerse el documento, snapshot, geometría de scroll y criterios de observación,
sin carga activa ni continuación habilitada. Repetir la comprobación sin otro scroll
no suma un ciclo. Cambios de URLs, contexto, carga o estado del fondo, o un fallo
de comprobación/scroll reinician la secuencia; si cambia el snapshot, recogerlo
antes de establecer una nueva observación inicial. También admite evidencia de
un marcador explícito visible o un control de continuación visible y deshabilitado,
con estabilidad, cobertura completa y sin carga activa o continuación habilitada.

En la respuesta de esta herramienta, `stable_bottom_cycles_completed` indica los
ciclos completados y `stable_bottom_cycles_required` vale `2`. `site_exhausted`
es `true` cuando confirma el final, `false` cuando hay continuación habilitada y
`null` cuando no concluye. `recovery_action` indica la operación pendiente:
recoger un snapshot cambiado, esperar la carga, identificar el contenedor o
realizar el siguiente ciclo de scroll y comprobación. `ready_to_finalize=false`
no impide finalizar con cobertura completa y otras observaciones que acrediten
el final. Esta secuencia es propia de la herramienta opcional, no un requisito
del wrapper: la referencia puede usar evidencia textual de la página.

El wrapper valida la cobertura acumulada. La extracción sin progreso dispone de
un presupuesto de recuperación y persiste las URLs observadas fuera del modelo; véase
[recuperación de recogida de URLs](../../docs/MODEL_RUNTIME.md#recuperación-de-la-recogida-de-urls).

La unión se calcula a partir de los artifacts de los mensajes de esta invocación.
El archivo de progreso conserva las URLs observadas, pero no se importa
automáticamente al reintentar ni sustituye esos artifacts. El recuento de enlaces del DOM no
equivale al total de URLs únicas acumuladas, y `collected_count` tampoco acredita
por sí solo que se haya agotado el listado del sitio.

Prueba local con Vercel real, fixture de listado incremental y perfil temporal
independiente, sin llamadas al modelo:

```sh
RPA_RUN_BROWSER_LINKS_LIVE=1 .venv/bin/python -m pytest -o addopts='' tests/test_browser_links_live.py -q
```

La prueba admite `RPA_BROWSER_TEST_EXECUTABLE` con la ruta de un Chrome o
Chromium instalado, incluido Chrome for Testing. Arranca ese navegador con un
perfil temporal y conecta Vercel a su puerto CDP local; al terminar cierra solo
la sesión y el proceso de prueba. Esta opción no cambia la conexión del proyecto.

## Límites e integridad de las respuestas

`BrowserExecutor(max_output=24000)` limita la observación enviada al modelo. Para
los comandos ordinarios conserva el envoltorio JSON con `ok`, `exit_code`,
`stdout` y `stderr`; `stdout` contiene a su vez el JSON del CLI. El límite se
aplica al texto serializado de `stdout`, por lo que el envoltorio externo añade
espacio. Los presupuestos muy pequeños necesitan un mínimo diagnóstico de 512
caracteres.

`output.py` reduce estructuralmente las respuestas grandes: limita campos de
texto, conserva prefijos de arrays con elementos completos y señala los campos
omitidos. Nunca corta el JSON por caracteres ni acorta URLs o números para que
parezcan otros valores. Conserva los indicadores de éxito y error del CLI.

Toda omisión añade `truncated=true`, `output_complete=false`, `original_chars` y
`truncation` al envoltorio externo; el JSON de `stdout` incorpora `_rpa_output`
con `complete=false`. Esa metadata detalla rutas recortadas, campos y elementos
omitidos. `ok=true` solo indica que el proceso CLI terminó correctamente: no
certifica la integridad de la observación ni el éxito de la tarea. Las
herramientas compuestas que necesitan respuestas completas rechazan estas
salidas. `stderr` tiene un límite separado de 4000 caracteres; recortarlo añade
`stderr_truncated` sin marcar incompleto un `stdout` válido.

El transporte del CLI usa `--max-output=max(max_output, 2000000)` para recibir el
JSON antes de aplicar el presupuesto del modelo. Si el CLI entrega JSON inválido
o ya recortado, el ejecutor devuelve un error estructurado de salida incompleta;
no reconstruye datos parciales. `browser_get_links` ajusta el tamaño de cada lote
antes de almacenarlo íntegro en el artifact y proporciona `next_unread_offset`
para continuar desde la cobertura acumulada; `next_offset` describe solo el lote
actual. Solo la muestra inicial de hasta tres
URLs se expone al modelo, una vez por colección; el array completo permanece
fuera de su contexto.

## Convenciones

Las plantillas de comando usan una sintaxis compacta:

| Plantilla | Significado |
| --- | --- |
| `{campo}` | Valor posicional obligatorio |
| `{--flag:campo}` | Flag opcional con valor (`--flag valor`) |
| `{?--flag:campo}` | Switch booleano: se añade solo si el valor es verdadero |
| `{*campo}` | Lista variádica de posicionales |
| `{-i:campo}` | Flag corto (`-i`) |

Tipos de argumento: `str`, `int`, `float`, `bool`, `json`, `list`.
En la tabla, **Req.** indica si el argumento es obligatorio.

## Índice de grupos

| Grupo | Módulo | Tools |
| --- | --- | --- |
| [Core](#core) | [`core.py`](tools/core.py) | 29 |
| [Get info](#get-info) | [`getInfo.py`](tools/getInfo.py) | 10 |
| [Check state](#check-state) | [`checkState.py`](tools/checkState.py) | 3 |
| [Find elements](#find-elements) | [`findElements.py`](tools/findElements.py) | 10 |
| [Wait](#wait) | [`wait.py`](tools/wait.py) | 7 |
| [Clipboard](#clipboard) | [`clipboard.py`](tools/clipboard.py) | 4 |
| [Mouse](#mouse) | [`mouse.py`](tools/mouse.py) | 4 |
| [Settings](#settings) | [`settings.py`](tools/settings.py) | 7 |
| [Downloads](#downloads) | [`downloads.py`](tools/downloads.py) | 2 |
| [Cookies & storage](#cookies-storage) | [`cookiesAndStorage.py`](tools/cookiesAndStorage.py) | 9 |
| [Network](#network) | [`network.py`](tools/network.py) | 6 |
| [Tabs & frames](#tabs-frames) | [`tabsAndFrames.py`](tools/tabsAndFrames.py) | 6 |
| [Dialogs](#dialogs) | [`dialogs.py`](tools/dialogs.py) | 3 |
| [Streaming](#streaming) | [`streaming.py`](tools/streaming.py) | 3 |
| [Debug](#debug) | [`debug.py`](tools/debug.py) | 11 |
| [Auth vault](#auth-vault) | [`authVault.py`](tools/authVault.py) | 9 |
| [Confirmation](#confirmation) | [`confirmation.py`](tools/confirmation.py) | 2 |
| [State management](#state-management) | [`stateManagement.py`](tools/stateManagement.py) | 7 |
| [Sessions](#sessions) | [`sessions.py`](tools/sessions.py) | 2 |
| [Chrome profiles](#chrome-profiles) | [`chromeProfiles.py`](tools/chromeProfiles.py) | 1 |
| [Dashboard](#dashboard) | [`dashboard.py`](tools/dashboard.py) | 2 |
| [Doctor](#doctor) | [`doctor.py`](tools/doctor.py) | 1 |
| [Chat](#chat) | [`chat.py`](tools/chat.py) | 1 |
| [Navigation](#navigation) | [`navigation.py`](tools/navigation.py) | 4 |
| [Pre-navigation setup](#pre-navigation-setup) | [`preNavigationSetup.py`](tools/preNavigationSetup.py) | 1 |
| [React / Web Vitals](#react-web-vitals) | [`reactWebVitals.py`](tools/reactWebVitals.py) | 6 |
| [Accessibility audits](#accessibility-audits) | [`accessibilityAudits.py`](tools/accessibilityAudits.py) | 1 |
| [Init scripts](#init-scripts) | [`initScripts.py`](tools/initScripts.py) | 1 |
| [MCP server](#mcp-server) | [`mcpServer.py`](tools/mcpServer.py) | 1 |
| [Controls](#controles-y-capturas-en-el-agente) | [`controls.py`](controls.py) | 2 locales |
| [Extraction](#extracción-de-enlaces) | [`links.py`](links.py), [`collection_end.py`](collection_end.py) | 2 locales |

Además existen **5 grupos alias** que reexportan tools ya registradas;
ver [Grupos alias](#grupos-alias).

## Referencia de herramientas

### Core

Módulo: [`core.py`](tools/core.py) · 29 tools

#### `browser_open`

Launch a browser, optionally navigate to a URL. Aliases: goto, navigate.

```
open {url}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `url` | string | no | URL to navigate to |
| `headed` | boolean | no | Show browser window |

#### `browser_read`

Read agent-friendly text from an explicit URL or the rendered current tab; optionally filter, outline, use llms.txt or require Markdown.

```
read {url} {--filter:filter} {?--outline:outline} {--llms:llms} {?--require-md:require_md} {?--raw:raw} {--timeout:timeout_ms}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `url` | string | no | Optional HTTP URL |
| `filter` | string | no | Text to filter matching sections |
| `outline` | boolean | no | Heading outline only |
| `llms` | string | no | Choose index or full llms document |
| `require_md` | boolean | no | Require text markdown |
| `raw` | boolean | no | Print raw HTTP body |
| `timeout_ms` | integer | no | Request timeout in milliseconds |

#### `browser_click`

Click an element using its CSS selector or snapshot ref. Optionally open a link in a new tab.

```
click {selector} {?--new-tab:new_tab} {?--human:human}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | Selector or @e ref |
| `new_tab` | boolean | no | Open link in new tab |
| `human` | boolean | no | Human-like pointer motion |

#### `browser_dblclick`

Double-click a visible, enabled element.

```
dblclick {selector}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | CSS selector or ref |

#### `browser_fill`

Clear existing text and fill an input.

```
fill {selector} {text}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | CSS selector or ref |
| `text` | string | sí | Replacement input text |

#### `browser_type`

Type text into an element using typing events.

```
type {selector} {text}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | CSS selector or ref |
| `text` | string | sí | Text to type |

#### `browser_press`

Press a keyboard key or combination; alias key.

```
press {key}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `key` | string | sí | Key like Enter or Control+a |

#### `browser_keyboard_type`

Type text at the currently focused element without a selector.

```
keyboard type {text}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `text` | string | sí | Text to type |

#### `browser_keyboard_inserttext`

Insert text at current focus without generating key events.

```
keyboard inserttext {text}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `text` | string | sí | Text to insert |

#### `browser_keydown`

Hold a keyboard key down.

```
keydown {key}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `key` | string | sí | Key to hold |

#### `browser_keyup`

Release a held keyboard key.

```
keyup {key}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `key` | string | sí | Key to release |

#### `browser_hover`

Move the pointer over an element.

```
hover {selector}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | CSS selector or ref |

#### `browser_focus`

Focus an element.

```
focus {selector}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | CSS selector or ref |

#### `browser_select`

Select a dropdown option by value or visible label.

```
select {selector} {value}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | CSS selector or ref |
| `value` | string | sí | Option value or label |

#### `browser_check`

Check a checkbox.

```
check {selector}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | Checkbox selector or ref |

#### `browser_uncheck`

Uncheck a checkbox.

```
uncheck {selector}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | Checkbox selector or ref |

#### `browser_scroll`

Scroll up/down/left/right by pixels, optionally within an element.

```
scroll {direction} {pixels} {--selector:selector}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `direction` | string | sí | up down left right |
| `pixels` | integer | no | Number of pixels |
| `selector` | string | no | Scrollable container selector |

#### `browser_scrollintoview`

Scroll an element into the viewport.

```
scrollintoview {selector}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | CSS selector or ref |

#### `browser_drag`

Drag an element to a target element; supports human-like movement.

```
drag {source} {target} {?--human:human}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `source` | string | sí | Source selector |
| `target` | string | sí | Destination selector |
| `human` | boolean | no | Human-like drag |

#### `browser_upload`

Upload one or more local files to a file input.

```
upload {selector} {*files}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | File input selector |
| `files` | array[string] | sí | List of local file paths |

#### `browser_screenshot`

Capture viewport or full-page screenshot, optionally annotate elements, skip unchanged frames, set comparison threshold and JPEG settings.

```
screenshot {path} {?--full:full} {?--annotate:annotate} {?--if-changed:if_changed} {--threshold:threshold} {--screenshot-dir:screenshot_dir} {--screenshot-format:format} {--screenshot-quality:quality}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `path` | string | no | Output path |
| `full` | boolean | no | Full page |
| `annotate` | boolean | no | Label interactive elements |
| `if_changed` | boolean | no | Skip unchanged image |
| `threshold` | number | no | Maximum unchanged fraction |
| `screenshot_dir` | string | no | Directory |
| `format` | string | no | png or jpeg |
| `quality` | integer | no | JPEG quality 0 to 100 |

#### `browser_pdf`

Save the active page as a PDF file.

```
pdf {path}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `path` | string | sí | Output PDF path |

#### `browser_snapshot`

Get accessibility snapshot with @e refs; optionally interactive-only, delta or reset baseline.

```
snapshot {?-i:interactive} {?--delta:delta} {?--full:full}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `interactive` | boolean | no | Interactive elements only |
| `delta` | boolean | no | Return changes since previous snapshot |
| `full` | boolean | no | Reset delta baseline |

#### `browser_eval` · 🔒 sensible

Execute JavaScript in page context. Restricted to trusted-agent configurations.

```
eval {javascript}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `javascript` | string | sí | JavaScript expression or statements |

#### `browser_connect` · 🔒 sensible

Attach to a browser via CDP port or WebSocket URL.

```
connect {target}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `target` | string | sí | CDP port or URL |

#### `browser_webmcp_list`

List page-provided experimental WebMCP tools, optionally inspect one full schema in a specific frame.

```
webmcp list {tool} {--frame:frame} {?--json:json_output}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `tool` | string | no | Tool name to inspect |
| `frame` | string | no | Frame identifier |
| `json_output` | boolean | no | Structured JSON |

#### `browser_webmcp_invoke` · 🔒 sensible

Invoke a discovered page WebMCP tool with parameters stored in a local JSON file.

```
webmcp invoke {tool} --params {params_file}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `tool` | string | sí | WebMCP tool name |
| `params_file` | string | sí | Path to JSON parameters, prefixed with @ |

#### `browser_close`

Close current browser session or all active sessions.

```
close {?--all:all_sessions}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `all_sessions` | boolean | no | Close every session |

#### `browser_mcp_call` · 🔒 sensible

Call a named agent-browser MCP tool with JSON arguments.

```
mcp call {tool} {arguments}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `tool` | string | sí | MCP tool name |
| `arguments` | object (JSON) | sí | JSON object of tool inputs |

### Get info

Módulo: [`getInfo.py`](tools/getInfo.py) · 10 tools

#### `browser_get_text`

Return an element's textContent.

```
get text {selector}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | Element selector |

#### `browser_get_html`

Return an element's innerHTML.

```
get html {selector}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | Element selector |

#### `browser_get_value`

Return an input element's current value.

```
get value {selector}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | Element selector |

#### `browser_get_attr`

Return an attribute of an element.

```
get attr {selector} {attribute}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | Element selector |
| `attribute` | string | sí | Attribute name |

#### `browser_get_title`

Read active page title.

```
get title
```

Sin argumentos.

#### `browser_get_url`

Read active page URL.

```
get url
```

Sin argumentos.

#### `browser_get_cdp_url`

Read browser CDP WebSocket endpoint.

```
get cdp-url
```

Sin argumentos.

#### `browser_get_count`

Count elements matching selector.

```
get count {selector}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | Element selector |

#### `browser_get_box`

Read element bounding box.

```
get box {selector}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | Element selector |

#### `browser_get_styles`

Read element computed CSS styles.

```
get styles {selector}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | Element selector |

### Check state

Módulo: [`checkState.py`](tools/checkState.py) · 3 tools

#### `browser_is_visible`

Test whether an element is visible.

```
is visible {selector}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | Element selector |

#### `browser_is_enabled`

Test whether an element is enabled.

```
is enabled {selector}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | Element selector |

#### `browser_is_checked`

Test whether a checkbox is checked.

```
is checked {selector}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | Checkbox selector |

### Find elements

Módulo: [`findElements.py`](tools/findElements.py) · 10 tools

#### `browser_find_role`

Locate by accessibility role; optional accessible name, exact match, then click/fill/check/hover/read text.

```
find role {locator} {action} {value} {--name:name} {?--exact:exact}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `locator` | string | sí | ARIA role |
| `action` | string | sí | click fill check hover or text |
| `value` | string | no | Value required for fill |
| `name` | string | no | Accessible name |
| `exact` | boolean | no | Exact case-sensitive accessible-name match |

#### `browser_find_text`

Locate by visible text and perform an action.

```
find text {locator} {action} {value} {?--exact:exact}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `locator` | string | sí | Visible text |
| `action` | string | sí | click fill check hover or text |
| `value` | string | no | Fill value |
| `exact` | boolean | no | Exact matching |

#### `browser_find_label`

Locate by associated form label and perform an action.

```
find label {locator} {action} {value} {?--exact:exact}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `locator` | string | sí | Form label |
| `action` | string | sí | click fill check hover or text |
| `value` | string | no | Fill value |
| `exact` | boolean | no | Exact matching |

#### `browser_find_placeholder`

Locate by placeholder and perform an action.

```
find placeholder {locator} {action} {value} {?--exact:exact}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `locator` | string | sí | Placeholder |
| `action` | string | sí | click fill check hover or text |
| `value` | string | no | Fill value |
| `exact` | boolean | no | Exact matching |

#### `browser_find_alt`

Locate by image alt text and perform an action.

```
find alt {locator} {action} {value} {?--exact:exact}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `locator` | string | sí | Alt text |
| `action` | string | sí | click fill check hover or text |
| `value` | string | no | Fill value |
| `exact` | boolean | no | Exact matching |

#### `browser_find_title`

Locate by title attribute and perform an action.

```
find title {locator} {action} {value} {?--exact:exact}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `locator` | string | sí | Title attribute |
| `action` | string | sí | click fill check hover or text |
| `value` | string | no | Fill value |
| `exact` | boolean | no | Exact matching |

#### `browser_find_testid`

Locate by data-testid attribute and perform an action.

```
find testid {locator} {action} {value}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `locator` | string | sí | Test ID |
| `action` | string | sí | click fill check hover or text |
| `value` | string | no | Fill value |

#### `browser_find_first`

Target first element matching CSS selector and perform an action.

```
find first {locator} {action} {value}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `locator` | string | sí | CSS selector |
| `action` | string | sí | click fill check hover or text |
| `value` | string | no | Fill value |

#### `browser_find_last`

Target last element matching CSS selector and perform an action.

```
find last {locator} {action} {value}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `locator` | string | sí | CSS selector |
| `action` | string | sí | click fill check hover or text |
| `value` | string | no | Fill value |

#### `browser_find_nth`

Target zero-based Nth element matching CSS selector and perform an action.

```
find nth {index} {locator} {action} {value}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `index` | integer | sí | Zero-based index |
| `locator` | string | sí | CSS selector |
| `action` | string | sí | click fill check hover or text |
| `value` | string | no | Fill value |

### Wait

Módulo: [`wait.py`](tools/wait.py) · 7 tools

#### `browser_wait_selector`

Wait for an element, optionally until hidden or another state.

```
wait {selector} {--state:state}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | CSS selector |
| `state` | string | no | Element state such as hidden |

#### `browser_wait_ms`

Wait a fixed number of milliseconds; prefer condition-based waits.

```
wait {milliseconds}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `milliseconds` | integer | sí | Milliseconds |

#### `browser_wait_text`

Wait until the page contains a substring.

```
wait --text {text}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `text` | string | sí | Substring |

#### `browser_wait_url`

Wait for a URL glob pattern.

```
wait --url {pattern}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `pattern` | string | sí | Glob pattern |

#### `browser_wait_load`

Wait for DOMContentLoaded, load or networkidle event.

```
wait --load {state}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `state` | string | sí | domcontentloaded load or networkidle |

#### `browser_wait_fn` · 🔒 sensible

Wait for a JavaScript predicate to become true.

```
wait --fn {javascript}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `javascript` | string | sí | JavaScript condition |

#### `browser_wait_download`

Wait for oldest unclaimed download; optionally move it to path.

```
wait --download {path}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `path` | string | no | Optional output path |

### Clipboard

Módulo: [`clipboard.py`](tools/clipboard.py) · 4 tools

#### `browser_clipboard_read`

Read text from browser clipboard.

```
clipboard read
```

Sin argumentos.

#### `browser_clipboard_write`

Write text into browser clipboard.

```
clipboard write {text}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `text` | string | sí | Text to write |

#### `browser_clipboard_copy`

Copy current browser selection using Ctrl+C.

```
clipboard copy
```

Sin argumentos.

#### `browser_clipboard_paste`

Paste browser clipboard using Ctrl+V.

```
clipboard paste
```

Sin argumentos.

### Mouse

Módulo: [`mouse.py`](tools/mouse.py) · 4 tools

#### `browser_mouse_move`

Move cursor to coordinates, optionally using timed steps or deterministic human path.

```
mouse move {x} {y} {--duration:duration} {--steps:steps} {?--human:human} {--seed:seed}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `x` | integer | sí | X coordinate |
| `y` | integer | sí | Y coordinate |
| `duration` | integer | no | Movement duration ms |
| `steps` | integer | no | Number of move steps |
| `human` | boolean | no | Curved eased motion |
| `seed` | integer | no | Deterministic movement seed |

#### `browser_mouse_down`

Press mouse button without releasing it.

```
mouse down {button}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `button` | string | no | left right or middle |

#### `browser_mouse_up`

Release a pressed mouse button.

```
mouse up {button}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `button` | string | no | left right or middle |

#### `browser_mouse_wheel`

Wheel-scroll vertically and optionally horizontally.

```
mouse wheel {dy} {dx}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `dy` | integer | sí | Vertical scroll delta |
| `dx` | integer | no | Horizontal scroll delta |

### Settings

Módulo: [`settings.py`](tools/settings.py) · 7 tools

#### `browser_set_viewport`

Set browser viewport width, height, and optional device pixel scale.

```
set viewport {width} {height} {scale}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `width` | integer | sí | Width pixels |
| `height` | integer | sí | Height pixels |
| `scale` | number | no | Device pixel ratio |

#### `browser_set_device`

Emulate a named device such as iPhone 14.

```
set device {name}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `name` | string | sí | Device name |

#### `browser_set_geo`

Emulate geolocation coordinates.

```
set geo {latitude} {longitude}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `latitude` | number | sí | Latitude |
| `longitude` | number | sí | Longitude |

#### `browser_set_offline`

Toggle browser offline network simulation.

```
set offline {mode}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `mode` | string | sí | on or off |

#### `browser_set_headers`

Set additional HTTP request headers for tabs.

```
set headers {headers}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `headers` | object (JSON) | sí | JSON object of headers |

#### `browser_set_credentials` · 🔒 sensible

Set HTTP Basic authentication for current and future tabs; treat password as secret.

```
set credentials {username} {password}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `username` | string | sí | Basic auth username |
| `password` | string | sí | Basic auth password |

#### `browser_set_media`

Emulate dark or light color scheme for session.

```
set media {scheme}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `scheme` | string | sí | dark or light |

### Downloads

Módulo: [`downloads.py`](tools/downloads.py) · 2 tools

#### `browser_download`

Click an element and save its download to a local path.

```
download {selector} {path}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | Element selector |
| `path` | string | sí | Download destination path |

#### `browser_download_wait`

Claim the oldest unclaimed download and optionally move it.

```
wait --download {path}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `path` | string | no | Optional destination |

### Cookies & storage

Módulo: [`cookiesAndStorage.py`](tools/cookiesAndStorage.py) · 9 tools

#### `browser_cookies`

List all browser cookies.

```
cookies
```

Sin argumentos.

#### `browser_cookies_set`

Create a browser cookie with optional privacy attributes.

```
cookies set {name} {value} {?--http-only:http_only} {--same-site:same_site} {--domain:domain} {--path:path} {?--secure:secure}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `name` | string | sí | Cookie name |
| `value` | string | sí | Cookie value |
| `http_only` | boolean | no | HTTP-only |
| `same_site` | string | no | Strict Lax or None |
| `domain` | string | no | Cookie domain |
| `path` | string | no | Cookie path |
| `secure` | boolean | no | Secure flag |

#### `browser_cookies_clear`

Delete browser cookies.

```
cookies clear
```

Sin argumentos.

#### `browser_storage_local`

Read entire localStorage or one key.

```
storage local {key}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `key` | string | no | Optional storage key |

#### `browser_storage_local_set`

Set a key in localStorage.

```
storage local set {key} {value}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `key` | string | sí | Storage key |
| `value` | string | sí | Storage value |

#### `browser_storage_local_clear`

Clear localStorage.

```
storage local clear
```

Sin argumentos.

#### `browser_storage_session`

Read entire sessionStorage or one key.

```
storage session {key}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `key` | string | no | Optional storage key |

#### `browser_storage_session_set`

Set a key in sessionStorage.

```
storage session set {key} {value}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `key` | string | sí | Storage key |
| `value` | string | sí | Storage value |

#### `browser_storage_session_clear`

Clear sessionStorage.

```
storage session clear
```

Sin argumentos.

### Network

Módulo: [`network.py`](tools/network.py) · 6 tools

#### `browser_network_route`

Intercept matching network requests; optionally abort, mock response, specify allowed CORS origin or resource type.

```
network route {url} {?--abort:abort} {--body:body} {--allow-origin:allow_origin} {--resource-type:resource_type}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `url` | string | sí | URL glob pattern |
| `abort` | boolean | no | Block matching requests |
| `body` | string | no | Mock response body |
| `allow_origin` | string | no | CORS allowed origin |
| `resource_type` | string | no | Filter resource type |

#### `browser_network_unroute`

Remove one or all network intercept routes.

```
network unroute {url}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `url` | string | no | URL pattern or omit all |

#### `browser_network_requests`

Inspect recorded network requests with URL type method and status filters or clear log.

```
network requests {?--clear:clear} {--filter:filter} {--type:resource_type} {--method:method} {--status:status}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `clear` | boolean | no | Clear log |
| `filter` | string | no | URL pattern |
| `resource_type` | string | no | Types e.g. xhr,fetch |
| `method` | string | no | HTTP method |
| `status` | string | no | Status e.g. 2xx |

#### `browser_network_request`

Inspect full request and response details by request ID.

```
network request {request_id}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `request_id` | string | sí | Tracked request ID |

#### `browser_network_har_start`

Start HAR recording, optionally including all bodies or metadata only.

```
network har start {--content:content}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `content` | string | no | all none or omit for text bodies |

#### `browser_network_har_stop`

Stop and export HAR to file.

```
network har stop {path}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `path` | string | no | Optional .har output |

### Tabs & frames

Módulo: [`tabsAndFrames.py`](tools/tabsAndFrames.py) · 6 tools

#### `browser_tab_list`

List tabs, showing stable tN IDs and labels.

```
tab
```

Sin argumentos.

#### `browser_tab_new`

Create browser tab with optional URL and stable label.

```
tab new {--label:label} {url}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `url` | string | no | Initial URL |
| `label` | string | no | Unique tab label |

#### `browser_tab_switch`

Select active browser tab by stable tN ID or label.

```
tab {tab}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `tab` | string | sí | Tab ID or label |

#### `browser_tab_close`

Close active tab or a specified tab ID or label.

```
tab close {tab}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `tab` | string | no | Tab ID or label |

#### `browser_window_new`

Open a new browser window.

```
window new
```

Sin argumentos.

#### `browser_frame_switch`

Enter iframe by CSS selector, @e ref, frame name or URL, or return to main.

```
frame {selector}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | Frame selector or main |

### Dialogs

Módulo: [`dialogs.py`](tools/dialogs.py) · 3 tools

#### `browser_dialog_accept`

Accept alert, confirm, or prompt with optional prompt text.

```
dialog accept {text}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `text` | string | no | Optional prompt response |

#### `browser_dialog_dismiss`

Dismiss active browser dialog.

```
dialog dismiss
```

Sin argumentos.

#### `browser_dialog_status`

Check whether a JavaScript dialog is open.

```
dialog status
```

Sin argumentos.

### Streaming

Módulo: [`streaming.py`](tools/streaming.py) · 3 tools

#### `browser_stream_enable`

Enable WebSocket runtime streaming on an automatic or chosen local port.

```
stream enable {--port:port}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `port` | integer | no | Optional port |

#### `browser_stream_status`

Inspect streaming enabled state, port, connections and screencasting.

```
stream status
```

Sin argumentos.

#### `browser_stream_disable`

Disable runtime WebSocket streaming.

```
stream disable
```

Sin argumentos.

### Debug

Módulo: [`debug.py`](tools/debug.py) · 11 tools

#### `browser_trace_start`

Begin browser trace recording.

```
trace start
```

Sin argumentos.

#### `browser_trace_stop`

Stop browser tracing and save file.

```
trace stop {path}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `path` | string | no | Trace output path |

#### `browser_profiler_start`

Start Chrome DevTools performance profiler.

```
profiler start
```

Sin argumentos.

#### `browser_profiler_stop`

Stop and export Chrome performance profile.

```
profiler stop {path}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `path` | string | no | Optional profile file |

#### `browser_record_start`

Record browser video (.webm or .mp4) with configurable FPS, cursor and contact sheet.

```
record start {path} {--fps:fps} {?--cursor:cursor} {?--contact-sheet:contact_sheet} {--contact-sheet-threshold:threshold}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `path` | string | sí | Output .webm or .mp4 |
| `fps` | integer | no | Frames per second 1 to 60 |
| `cursor` | boolean | no | Animated mouse cursor |
| `contact_sheet` | boolean | no | Timestamped screenshot summary |
| `threshold` | number | no | Contact-sheet frame difference threshold |

#### `browser_record_stop`

Stop recording and save browser video.

```
record stop
```

Sin argumentos.

#### `browser_record_restart`

Stop current recording and begin a new one.

```
record restart {path}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `path` | string | sí | New video output path |

#### `browser_console`

Inspect page console messages, clear log, or use raw JSON output.

```
console {?--clear:clear} {?--json:json_output}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `clear` | boolean | no | Clear messages |
| `json_output` | boolean | no | Structured console entries |

#### `browser_errors`

Inspect JavaScript page errors or clear error log.

```
errors {?--clear:clear}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `clear` | boolean | no | Clear errors |

#### `browser_highlight`

Visually highlight a matched element.

```
highlight {selector}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `selector` | string | sí | Element selector |

#### `browser_inspect`

Open Chrome DevTools on active browser page.

```
inspect
```

Sin argumentos.

### Auth vault

Módulo: [`authVault.py`](tools/authVault.py) · 9 tools

#### `browser_auth_save` · 🔒 sensible

Save named authentication profile; password is supplied through stdin rather than a CLI flag.

```
auth save {name} --url {url} --username {username} --password-stdin {--username-selector:username_selector} {--password-selector:password_selector} {--submit-selector:submit_selector}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `name` | string | sí | Profile name |
| `url` | string | sí | Login URL |
| `username` | string | sí | Username |
| `password` | string | sí | Password sent via stdin |
| `username_selector` | string | no | Username input selector |
| `password_selector` | string | no | Password input selector |
| `submit_selector` | string | no | Submit button selector |

#### `browser_auth_login`

Log in with saved auth profile or credential provider, optionally staying on current page and overriding selectors.

```
auth login {name} {?--no-navigate:no_navigate} {--credential-provider:credential_provider} {--item:item} {--url:url} {--username-selector:username_selector} {--password-selector:password_selector} {--submit-selector:submit_selector}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `name` | string | sí | Auth profile |
| `no_navigate` | boolean | no | Keep current URL after origin validation |
| `credential_provider` | string | no | Plugin name |
| `item` | string | no | Vault item ref |
| `url` | string | no | Expected login origin URL |
| `username_selector` | string | no | Username selector |
| `password_selector` | string | no | Password selector |
| `submit_selector` | string | no | Submit selector |

#### `browser_auth_list`

List saved credential profile names and URLs without secrets.

```
auth list
```

Sin argumentos.

#### `browser_auth_show`

Show metadata of a named auth profile without exposing password.

```
auth show {name}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `name` | string | sí | Profile name |

#### `browser_auth_delete`

Delete a stored authentication profile.

```
auth delete {name}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `name` | string | sí | Profile name |

#### `browser_plugin_add` · 🔒 sensible

Install an agent-browser plugin from npm or GitHub.

```
plugin add {reference}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `reference` | string | sí | NPM or GitHub plugin reference |

#### `browser_plugin_list`

List configured plugins.

```
plugin list
```

Sin argumentos.

#### `browser_plugin_show`

Inspect one installed plugin.

```
plugin show {name}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `name` | string | sí | Plugin name |

#### `browser_plugin_run` · 🔒 sensible

Invoke a configured plugin capability with JSON payload.

```
plugin run {name} {kind} --payload {payload}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `name` | string | sí | Plugin name |
| `kind` | string | sí | Plugin request type |
| `payload` | object (JSON) | sí | Plugin JSON arguments |

### Confirmation

Módulo: [`confirmation.py`](tools/confirmation.py) · 2 tools

#### `browser_confirm` · 🔒 sensible

Approve a pending action previously guarded by --confirm-actions.

```
confirm {confirmation_id}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `confirmation_id` | string | sí | Confirmation token |

#### `browser_deny`

Reject a pending guarded action.

```
deny {confirmation_id}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `confirmation_id` | string | sí | Confirmation token |

### State management

Módulo: [`stateManagement.py`](tools/stateManagement.py) · 7 tools

#### `browser_state_save`

Save current browser authentication/storage state as a JSON file.

```
state save {path}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `path` | string | sí | Output state file |

#### `browser_state_load`

Load saved browser authentication/storage state from file.

```
state load {path}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `path` | string | sí | Saved state file |

#### `browser_state_list`

List stored browser-state files.

```
state list
```

Sin argumentos.

#### `browser_state_show`

Summarize a saved browser state file.

```
state show {file}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `file` | string | sí | State name or file |

#### `browser_state_rename`

Rename an existing browser state file.

```
state rename {old_name} {new_name}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `old_name` | string | sí | Existing state |
| `new_name` | string | sí | New state name |

#### `browser_state_clear` · 🔒 sensible

Clear state for one session or all sessions.

```
state clear {name} {?--all:all_states}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `name` | string | no | Session name |
| `all_states` | boolean | no | Clear every saved state |

#### `browser_state_clean` · 🔒 sensible

Delete saved state files older than a given number of days.

```
state clean --older-than {days}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `days` | integer | sí | Age in days |

### Sessions

Módulo: [`sessions.py`](tools/sessions.py) · 2 tools

#### `browser_session`

Display active browser session name.

```
session
```

Sin argumentos.

#### `browser_session_list`

List active named browser sessions.

```
session list
```

Sin argumentos.

### Chrome profiles

Módulo: [`chromeProfiles.py`](tools/chromeProfiles.py) · 1 tool

#### `browser_profiles`

List available local Chrome profiles; optionally output JSON.

```
profiles {?--json:json_output}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `json_output` | boolean | no | Return structured JSON |

### Dashboard

Módulo: [`dashboard.py`](tools/dashboard.py) · 2 tools

#### `browser_dashboard_start` · 🔒 sensible

Start browser dashboard server with optional port and explicit HTTPS allowed origins.

```
dashboard start {--port:port} {--allowed-origins:allowed_origins}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `port` | integer | no | Dashboard port |
| `allowed_origins` | string | no | Allowed HTTPS reverse-proxy origins |

#### `browser_dashboard_stop`

Stop browser dashboard server.

```
dashboard stop
```

Sin argumentos.

### Doctor

Módulo: [`doctor.py`](tools/doctor.py) · 1 tool

#### `browser_doctor` · 🔒 sensible

Diagnose Chrome, daemons, config, providers, environment and networking; optionally run quick offline, repairs, or WebGPU test.

```
doctor {?--offline:offline} {?--quick:quick} {?--fix:fix} {?--webgpu:webgpu} {?--json:json_output}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `offline` | boolean | no | No network calls |
| `quick` | boolean | no | Fast local checks |
| `fix` | boolean | no | Repair failures potentially destructively |
| `webgpu` | boolean | no | Test GPU rendering |
| `json_output` | boolean | no | Structured results |

### Chat

Módulo: [`chat.py`](tools/chat.py) · 1 tool

#### `browser_chat` · 🔒 sensible

Use the built-in AI chat command to perform a natural-language browser task (requires AI_GATEWAY_API_KEY).

```
chat {instruction}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `instruction` | string | sí | Natural-language task |

### Navigation

Módulo: [`navigation.py`](tools/navigation.py) · 4 tools

#### `browser_back`

Navigate backward in browsing history.

```
back
```

Sin argumentos.

#### `browser_forward`

Navigate forward in browsing history.

```
forward
```

Sin argumentos.

#### `browser_reload`

Reload current page.

```
reload
```

Sin argumentos.

#### `browser_pushstate`

Navigate inside an SPA using Next.js router or History API.

```
pushstate {url}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `url` | string | sí | Client-side route URL |

### Pre-navigation setup

Módulo: [`preNavigationSetup.py`](tools/preNavigationSetup.py) · 1 tool

#### `browser_batch` · 🔒 sensible

Execute several CLI commands in one process; use JSON arrays of argument tokens, stop on failure if requested.

```
batch {?--bail:bail} {?--omit-command:omit_command}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `commands` | array[string] | sí | List of tokenized command lists |
| `bail` | boolean | no | Stop on first error |
| `omit_command` | boolean | no | Hide commands in JSON output |

### React / Web Vitals

Módulo: [`reactWebVitals.py`](tools/reactWebVitals.py) · 6 tools

#### `browser_react_tree`

Show React component/Fiber tree; launch must have --enable react-devtools.

```
react tree
```

Sin argumentos.

#### `browser_react_inspect`

Inspect React Fiber component ID.

```
react inspect {fiber_id}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `fiber_id` | string | sí | React Fiber identifier |

#### `browser_react_renders_start`

Start React Fiber render profiling.

```
react renders start
```

Sin argumentos.

#### `browser_react_renders_stop`

Stop React render profiling and optionally return JSON.

```
react renders stop {?--json:json_output}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `json_output` | boolean | no | Structured profiling data |

#### `browser_react_suspense`

Classify React Suspense boundaries, optionally dynamic-only and JSON.

```
react suspense {?--only-dynamic:only_dynamic} {?--json:json_output}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `only_dynamic` | boolean | no | Hide static boundaries |
| `json_output` | boolean | no | Structured results |

#### `browser_vitals`

Measure LCP CLS TTFB FCP INP and hydration for current or requested site.

```
vitals {url} {?--json:json_output}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `url` | string | no | Site URL |
| `json_output` | boolean | no | Structured metrics |

### Accessibility audits

Módulo: [`accessibilityAudits.py`](tools/accessibilityAudits.py) · 1 tool

#### `browser_a11y`

Run embedded axe-core accessibility audit, optionally navigating to URL; filter WCAG tags, subtree and JSON output.

```
a11y {url} {--tags:tags} {--selector:selector} {?--json:json_output}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `url` | string | no | URL to audit or current page |
| `tags` | string | no | Rule tags like wcag2a,wcag2aa |
| `selector` | string | no | Subtree selector |
| `json_output` | boolean | no | Structured axe results |

### Init scripts

Módulo: [`initScripts.py`](tools/initScripts.py) · 1 tool

#### `browser_removeinitscript`

Remove an earlier registered browser init script by identifier.

```
removeinitscript {identifier}
```

| Argumento | Tipo | Req. | Descripción |
| --- | --- | --- | --- |
| `identifier` | string | sí | Init script ID |

### MCP server

Módulo: [`mcpServer.py`](tools/mcpServer.py) · 1 tool

#### `browser_mcp_server_info`

Explain how to launch 'agent-browser mcp' in a separate persistent stdio subprocess; do not run a blocking server as a tool.

```
mcp --help
```

Sin argumentos.

## Grupos alias

La documentación de agent-browser describe algunas secciones que son variantes de
secciones ya registradas. No crean tools nuevas: las reexportan bajo otro nombre de grupo.

| Grupo alias | Tool | Origen |
| --- | --- | --- |
| Read agent-friendly text | `browser_read` | Core |
| Batch execution | `browser_batch` | Pre-navigation setup |
| Snapshot deltas | `browser_snapshot` | Core |
| Iframe support | `browser_frame_switch` | Tabs & frames |
| Stable tab ids and labels | `browser_tab_switch` | Tabs & frames |

`get_toolset()` deduplica por nombre, así que un alias nunca duplica una tool en el
listado plano.

## Herramientas sensibles

Estas tools quedan fuera del set por defecto. Para usarlas:

```python
executor = BrowserExecutor(enable_sensitive=True)
```

| Tool | Grupo |
| --- | --- |
| `browser_auth_save` | Auth vault |
| `browser_batch` | Pre-navigation setup |
| `browser_chat` | Chat |
| `browser_confirm` | Confirmation |
| `browser_connect` | Core |
| `browser_dashboard_start` | Dashboard |
| `browser_doctor` | Doctor |
| `browser_eval` | Core |
| `browser_mcp_call` | Core |
| `browser_plugin_add` | Auth vault |
| `browser_plugin_run` | Auth vault |
| `browser_set_credentials` | Settings |
| `browser_state_clean` | State management |
| `browser_state_clear` | State management |
| `browser_wait_fn` | Wait |
| `browser_webmcp_invoke` | Core |

## Flujo típico

1. `browser_open` — abre el navegador (o `browser_connect` a un CDP existente).
2. `browser_snapshot` — obtiene el árbol de la página; los elementos quedan referenciados
   con refs (`@e…`) que se pueden pasar como selector en los pasos siguientes.
3. `browser_click` / `browser_fill` — actúa sobre un selector o un ref.
4. `browser_get_text` / `browser_get_html` — lee el resultado.
5. `browser_close` — cierra la sesión.

