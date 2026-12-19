# RPA Challenge OCR

El escenario de referencia ejecuta el [reto OCR](https://rpachallengeocr.azurewebsites.net/)
con navegador, descargas HTTP, OCR local y validación del CSV. Usa
`WorkflowExecutor` y las mismas herramientas disponibles para los agentes.

Hay dos vías independientes:

- **Escenario reproducible:** `tests/rpa_challenge_ocr.py` ejecuta un plan explícito
  mediante adaptadores `FunctionAgent`. No llama a un LLM ni necesita sus
  credenciales. Los selectores y las reglas para las dos plantillas observadas
  están en `orchestration/workflows/ocr_challenge.py`.
- **Flujo habitual con LLM:** `main.py` registra `DocumentAgent` con ID `document`,
  junto a `browser`, `excel` y `system`. El planificador puede delegarle lectura
  documental. Esta vía usa el modelo configurado y no ejecuta automáticamente
  el escenario anterior.

## Instalación

Desde la raíz del proyecto, con Python 3.12 o posterior:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[document]'
```

El extra `document` instala Pillow y `regex`. También hacen falta Google Chrome
o Chromium y `agent-browser` accesible en `PATH`. El escenario abre su propio
perfil temporal de Chrome; `--chrome` permite indicar el ejecutable.

Tesseract debe estar instalado con el idioma inglés (`eng`). Para documentos
PDF hacen falta además `pdfinfo` y `pdftoppm`, incluidos en Poppler. El reto
actual utiliza imágenes JPG; el toolset documental también admite PDF.

Ejemplo de instalación de los backends en macOS con Homebrew:

```bash
brew install tesseract poppler
```

En Debian/Ubuntu:

```bash
sudo apt-get install tesseract-ocr tesseract-ocr-eng poppler-utils
```

Comprobación local, sin llamar al modelo:

```bash
.venv/bin/python -m agents.DocumentAgent --capabilities
agent-browser --version
tesseract --list-langs
```

## Ejecución real

```bash
.venv/bin/python tests/rpa_challenge_ocr.py --output-dir runs/ocr-mi-ejecucion --timezone UTC
```

Este comando inicia el reto y **sube el CSV al sitio** cuando supera todas las
validaciones. El directorio debe ser nuevo o estar vacío. Sin `--output-dir`,
se genera `runs/ocr-<fecha-hora>-<id>`. Cada ejecución crea una sesión nueva;
no se reutiliza el estado de una sesión anterior.

| Opción | Efecto |
|---|---|
| `--output-dir RUTA` | Directorio de resultados y evidencias. |
| `--timezone ZONA` | Zona IANA para fijar la fecha de corte; por defecto `UTC`. |
| `--chrome RUTA` | Ruta del ejecutable de Chrome/Chromium. |
| `--headed` | Muestra la ventana aislada. |
| `--url URL` | Cambia el destino; admite una fixture local con el mismo contrato. |

El proceso termina con código `0` únicamente si el workflow se completa y se
observa el mensaje de éxito del sitio. En otro caso devuelve `1` y conserva
el diagnóstico en `report.json`. La captura final es una evidencia adicional:
si falla, se registra `screenshot_error` sin inventar una captura.

## Secuencia y controles

1. Observa el sitio, sus enlaces a `example.csv` y las dos facturas de ejemplo.
   Descarga esos archivos, inspecciona el contrato CSV y fija una única fecha
   de referencia en la zona indicada.
2. Comprueba el OCR y los cuatro campos en ambas facturas de ejemplo antes
   de pulsar START.
3. Pulsa START una sola vez y espera la tabla regenerada. Lee las páginas
   de `#tableSandbox` hasta observar el control «siguiente» deshabilitado,
   conservando posición, ID, vencimiento y URL en cada fila.
4. Descarga todas las facturas a archivos únicos con extensión. Compara
   cada vencimiento con la fecha fijada; solo las facturas vencidas o con
   vencimiento ese día pasan a OCR y al CSV.
5. Extrae número, fecha, empresa emisora e importe. Guarda la evidencia OCR
   de cada campo y comprueba el SHA-256 para asociarla al archivo correcto.
   No usa el destinatario de «Bill To» como empresa emisora.
6. Normaliza fechas e importes con formatos explícitos y `Decimal`. Reconcilia
   todas las transacciones con las filas originales: ninguna factura elegible
   puede faltar, repetirse ni cambiar de posición.
7. Escribe y valida el CSV completo. Comprueba su hash inmediatamente antes
   de subirlo en la última página y observa la respuesta del sitio. El cambio
   del input de archivo ya envía el resultado: no hay una segunda pulsación
   de envío ni una subida automática adicional si el resultado es ambiguo.

El contrato actual tiene estas columnas, en este orden:

```text
ID,DueDate,InvoiceNo,InvoiceDate,CompanyName,TotalDue
```

El archivo usa UTF-8 sin BOM, comas y finales CRLF; las fechas son `DD-MM-YYYY`
y `TotalDue` contiene punto decimal y dos decimales, sin moneda ni separadores
de millares. Los identificadores permanecen como texto. La validación contrasta
también el dialecto de la plantilla descargada y el conjunto ordenado de filas.

## Herramientas reutilizables

`browser_read_table`, del grupo `Extraction`, devuelve columnas y filas con
texto y enlaces, manteniendo su asociación y orden. Solo lee las filas visibles
de la página DOM actual. `offset` y `snapshot_id` sirven para paginar ese resultado;
la navegación entre páginas del sitio pertenece al workflow. Las URL repetidas
no se eliminan. Una estructura ambigua o una salida truncada produce un error.

El [toolset documental](../toolset/document/README.md) aporta siete herramientas:
`document_capabilities`, `document_inspect`, `document_ocr`, `document_read_ocr`,
`document_view`, `document_extract_fields` y `document_validate_fields`.
La extracción genérica opera sobre OCR observado y conserva evidencia por campo.
Las reglas particulares del reto quedan en el escenario, no en estas herramientas.

El [catálogo de sistema](../toolset/system/CATALOG.md) contiene **256 herramientas
en 38 grupos**. El grupo `Data validation` incorpora `system_normalize_date`,
`system_compare_dates`, `system_normalize_decimal`, `system_inspect_csv` y
`system_validate_csv`. El escenario utiliza además las herramientas existentes
de reloj, descarga y escritura CSV. La disponibilidad efectiva de otros grupos
depende de los backends instalados.

En el flujo con LLM, `configurable.models.document` configura el modelo de
`DocumentAgent`; `configurable.document` admite `base_dir`, `groups`, `limits`
y las rutas de `tesseract`, `pdfinfo` y `pdftoppm`. El agente puede recibir imágenes
reales mediante `document_view` si el modelo configurado admite visión. El
escenario reproducible usa OCR local y reglas declarativas; no utiliza esa
revisión visual asistida por modelo.

## Artefactos y diagnóstico

| Ruta dentro de la ejecución | Contenido |
|---|---|
| `report.json` | Estado final, éxito observado, resultado validado y rutas de evidencia. |
| `result.csv` | CSV escrito; su mera existencia no acredita aceptación. |
| `result.png` | Captura final, si el navegador pudo generarla. |
| `reference/` | Plantilla CSV y facturas de ejemplo observadas. |
| `invoices/` | Facturas descargadas con posición, clave de ID y extensión. |
| `scenario_state.json` | Fecha de referencia, descargas/hashes, filas y marcas de START/subida. |
| `last_<tarea>.json` | Último resultado de cada tarea de referencia. |
| `workflow/plan.json` y `workflow/run.json` | Plan y estado del motor. |
| `workflow/execution.log` y `workflow/events.jsonl` | Progreso y detalle de eventos. |
| `workflow/checkpoints.sqlite` y `workflow/events.sqlite` | Persistencia de la ejecución. |

Para un fallo, consulta primero `report.json` y después `workflow/execution.log`.
El motor persiste resultados y transacciones; las salidas `last_<tarea>.json`
son únicamente el último resultado de cada nombre, no el historial completo.
Los `document_id` del OCR pertenecen al ejecutor vivo: tras cerrarlo, la
auditoría se apoya en las salidas persistidas y en los archivos con su hash.

## Alcance y verificación

Las reglas actuales cubren las dos plantillas publicadas por el reto. Una
factura con otro diseño, idioma o fecha, un OCR sin campos verificables, un
cambio de columnas o una tabla incompleta detiene la entrega. La validación
sintáctica no demuestra por sí sola que el OCR leyó correctamente cada carácter;
la aceptación del sitio es una comprobación adicional para este escenario.

El proceso usa descargas HTTP de enlaces públicos observados. Un portal que
requiera cookies, autenticación o generación de archivos por JavaScript necesita
adaptar su estrategia de descarga. No se hereda la sesión del navegador personal.

La fecha de corte se fija una vez; hay que elegir una zona horaria acorde con
la regla de negocio del destino. No se presume recuperación automática de una
sesión web perdida, ni se repite START o la subida cuando ya se ha registrado
su envío. Los límites operativos terminan con error explícito, no con resultados
parciales presentados como completos.

El **23 de noviembre de 2026** se verificó una ejecución real: 12 filas observadas,
12 facturas descargadas y 6 elegibles en el CSV. El sitio respondió
«You beat the challenge in 5.257 seconds.». Ese tiempo es el mostrado por el
sitio, no la duración total de preparación y ejecución. Evidencias locales:
[informe](../runs/ocr-verification/report.json),
[CSV](../runs/ocr-verification/result.csv) y
[captura](../runs/ocr-verification/result.png).
Este resultado corresponde a esa ejecución y al escenario explícito; no
certifica todos los planes que pueda generar el LLM ni futuras versiones del sitio.

Pruebas de los componentes, sin ejecutar el reto remoto:

```bash
.venv/bin/python -m pip install -e '.[document,dev]'
.venv/bin/python -m pytest tests/test_browser_tables.py tests/test_document_tools.py tests/test_document_agent.py tests/test_system_tabular.py tests/test_ocr_workflow.py
```

Las pruebas de DOM abren un perfil local aislado cuando hay Chrome disponible;
las pruebas documentales aíslan los backends externos y pueden omitirse si
faltan las dependencias Python opcionales. El escenario remoto verifica la
integración real con OCR y solo se ejecuta con el comando explícito indicado arriba.
