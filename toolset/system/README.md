# SystemAgent y toolset de sistema

Especialista RPA de archivos, carpetas, rutas, contenido, procesos, red y recursos
del equipo. El catálogo contiene implementaciones Python y adaptadores nativos;
las herramientas cuyo backend no existe se excluyen de la lista del modelo.
`system_capabilities` comunica el motivo concreto de indisponibilidad.

El [catálogo completo](CATALOG.md) enumera **256 herramientas en 38 grupos**,
con sus nombres reales y función. El grupo `Data validation` añade normalización
estricta de fechas e importes, comparación de vencimientos e inspección y
validación completa de CSV; el [escenario OCR](../../docs/rpa-challenge-ocr.md)
las utiliza con Browser y DocumentAgent.
La [matriz de plataformas](PLATFORM.md) documenta los adaptadores nativos.

## Uso directo, sin modelo

```python
import json
from toolset.system import SystemExecutor

with SystemExecutor(base_dir="/ruta/de/trabajo") as executor:
    print(executor.run("system_resolve_path", path="entradas"))
    print(executor.run("system_find_files", path="entradas", pattern="*.csv"))
    result = json.loads(executor.run(
        "system_copy_file", source="entradas/datos.csv",
        destination="salidas/datos.csv", collision="error", verify=True,
    ))
    if not result["ok"]:
        print(result["error"])
```

Los directorios del ejemplo deben existir. `system_create_directory` admite
`parents=True` para crearlos cuando formen parte del encargo. Las tools también
tienen `.invoke({...})`, `.ainvoke({...})` y esquemas Pydantic consultables:

```python
with SystemExecutor(base_dir=".", groups=["Paths", "Content"]) as executor:
    tools = {tool.name: tool for tool in executor.tools}
    print(tools["system_read_text"].args_schema.model_json_schema())
```

`groups` selecciona familias; los grupos no vacíos incluyen `Capabilities` para
mantener el descubrimiento. `groups=[]` construye un executor sin herramientas.
Las operaciones de un lote necesitan también `Files` y/o `Directories` habilitados.

## Agente y motor RPA

```python
from agents.SystemAgent import build_system_agent
from toolset.system import SystemExecutor

with SystemExecutor(base_dir="/ruta/de/trabajo") as executor:
    agent = build_system_agent(model=modelo_configurado, executor=executor)
    result = agent.invoke({"messages": [{
        "role": "user", "content": "Verifica los CSV de entradas y crea un manifiesto"
    }]})
```

La herramienta envolvente es `system_task(task: str, config: RunnableConfig)`,
registrada como `SystemAgent` con ID `system`. El cargador de `agents` la descubre
para el planificador y `main.crear_agentes()` incluye su `ToolAgent` ejecutable.
La configuración de modelo usa `configurable.models.system`; el modelo por
defecto y los reintentos HTTP siguen `agents/utils/model_config.py`.

```python
config = {
    "configurable": {
        "models": {"system": {"temperature": 0.0, "parallel_tool_calls": False}},
        "system": {
            "base_dir": "/ruta/de/trabajo",
            "state_dir": "/ruta/de/estado-del-robot",
            "limits": {"max_entries": 20000, "max_timeout": 600},
        },
    },
}
```

El agente conserva el executor entre tareas con la misma configuración. El
contexto conversacional y los grupos visibles se reinician por encargo; los jobs,
conexiones y handles del executor siguen vivos. Las invocaciones de una misma
instancia se serializan. `close_system_runtimes()` libera recursos al terminar
una aplicación que haya utilizado el envoltorio global. Con la factoría, la
propiedad y el cierre del executor corresponden al llamador.

El modelo recibe inicialmente grupos de uso frecuente. Puede llamar
`system_activate_tool_groups(groups=["Commands", "Jobs"])` para cambiar la
selección en el siguiente turno. El middleware limita cada selección a 96 tools;
el catálogo completo sigue registrado en el nodo ejecutor. La selección visual
no constituye un mecanismo de permisos. Al cambiar dependencias instaladas,
crea un executor nuevo para reconstruir las tools disponibles.

Importar `agents.SystemAgent` registra metadatos pero no crea un modelo, invoca
comandos, abre aplicaciones ni modifica el filesystem. El modelo se construye
al primer encargo. El CLI permite inspeccionar capacidades sin credenciales:

```bash
.venv/bin/python -m agents.SystemAgent --capabilities
.venv/bin/python -m agents.SystemAgent "Enumera los archivos CSV de ./entradas"
```

## Resultados, límites y rutas

- Éxito técnico: `{"ok": true, "data": ...}`. No certifica por sí solo el objetivo
  de negocio. Los estados `submitted`, `running`, `requested` y `failed` de un
  recurso deben interpretarse y verificarse.
- Fallo: `ok=false`, `error: {type,message,details}` y `technical_error` con
  alcance, causa, recomendación, reintentabilidad y posibilidad de efectos.
- Las mutaciones escriben un recibo de intención antes de actuar y uno de
  resultado después. Un recibo `started` tras un reinicio exige inspección;
  no provoca un reintento automático. Los recibos no contienen argv, cuerpos
  HTTP, documentos, variables de entorno ni valores de credenciales.
- Los resultados grandes, incluidos errores, se guardan como JSON completo
  y devuelven `result_path`. Un fallo conserva `ok=false` al externalizarse.
- Límites predeterminados: lectura de 1 MiB, escritura/transferencia de 64 MiB,
  salida de 1 MiB, recorridos de 10000 entradas, archivos comprimidos de 1 GiB
  descomprimido/10000 miembros y timeout máximo de 300 segundos. Se configuran
  con `SystemLimits` o el dict `limits`. Las copias locales usan streaming;
  no se limita un archivo copiado al tamaño del contexto del modelo.
- Las rutas relativas parten de `working_dir`; `~` corresponde al usuario real
  del proceso. Los enlaces de directorios padres se resuelven, preservando el
  enlace final como objeto salvo que se solicite seguirlo. `normalize_path`
  proporciona normalización puramente léxica. No hay expansión de shell.
- `base_dir` es una base de resolución, no un sandbox. Los procesos se ejecutan
  con los derechos del usuario que ejecuta Python. Las variables y el cambio
  de directorio del executor no modifican `os.environ` ni el cwd global.
- `state_dir` es persistente; por defecto es `base_dir/.rpa-system`. Sus rutas
  relativas se resuelven desde la base. Para mover/vaciar/eliminar el árbol de
  trabajo, configura un `state_dir` fuera del árbol afectado.

## Archivos, concurrencia y recuperación

Las escrituras de archivos publican un temporal en el mismo directorio. El modo
sin sobrescritura utiliza un enlace atómico y falla explícitamente si el
filesystem no lo admite. `overwrite` es explícito; `expected_hash` proporciona
una comprobación optimista. No es una exclusión mutua frente a otras aplicaciones.
Las operaciones de directorio, las copias entre volúmenes y los sistemas remotos
no tienen una transacción global: se reportan los efectos parciales.

Los lotes se preparan con `system_plan_file_operations` y se revisan mediante
`system_inspect_file_plan`. Persisten precondiciones y resultado por archivo.
`execute_file_plan(background=True)` permite consultar progreso y solicitar
cancelación entre operaciones. `reconcile_operation` compara los recursos reales
después de una interrupción: un efecto ambiguo permanece fallido. No reejecuta
comandos ni compensa otros sistemas. El orquestador sigue siendo dueño de sus
checkpoints y reintentos de tareas.

`lock_*` son leases cooperativos compartidos por executors con el mismo
`state_dir`, no bloqueos impuestos a todas las aplicaciones. Un lease caducado
puede ser adquirido por otro robot; su propietario anterior debe verificarlo.
`claim_file` reserva una entrada por renombrado en el mismo volumen; requiere que
el productor haya finalizado antes. El simple tamaño estable no prueba esa condición.

Los watches guardan snapshots y cursores. Capturan diferencias entre sondeos y
pueden perder cambios intermedios; un cursor caducado requiere volver a explorar.
Excluyen el estado interno del executor para no generar eventos por sus propios
recibos. Pueden vigilar ese directorio si se selecciona explícitamente como raíz.

Los backups son ZIP más sidecar con checksum y registro persistente. No preservan
todos los atributos específicos del filesystem. La papelera es recuperable y
gestionada por este agente, independiente de la papelera del escritorio.

ZIP/TAR bloquean rutas fuera del destino, enlaces, archivos especiales,
colisiones de nombres y expansión excesiva. La extracción exige un destino nuevo.
JSON Patch admite `add/remove/replace/test`; XML usa el subconjunto XPath de
ElementTree y rechaza DTD/entidades. Las plantillas son `string.Template`, sin código.

## Procesos, red y credenciales

- `run_command` usa `argv`, sin shell. `run_script` requiere intérprete explícito.
  Los jobs tienen captura limitada, stdin, deadline autónomo y cancelación.
  Un timeout puede dejar efectos y nunca dispara un reintento implícito.
- Se conservan hasta 64 jobs locales en memoria. Tras reiniciar Python no se
  reconstruyen sus pipes/handles; los recibos permiten detectar que hay que
  inspeccionar el proceso o sus resultados.
- La cancelación local mata el grupo propio en POSIX; en Windows termina el
  proceso directo. `terminate_process_tree` usa psutil e identidad PID+fecha
  de creación para operar sobre árboles existentes.
- HTTP admite referencias de credenciales, límites y publicación atómica de
  descargas. `download_file(resume=True)` conserva parciales verificados y usa
  Range/If-Range con ETag fuerte. Si no existe un validador fuerte reinicia la
  descarga. Un parcial modificado externamente o sin metadatos coherentes se
  rechaza; no se concatena a ciegas.
- Adaptadores remotos concretos: SSH/SFTP, FTPS, WebDAV HTTPS y S3.
  `system_remote_backends` enumera capacidades. Las sesiones remotas no se
  reconstruyen automáticamente tras reiniciar el proceso. La reanudación de
  transferencia implementada es HTTP; los otros conectores transfieren de nuevo.
- SSH requiere claves de host conocidas. Sus comandos usan quoting de shell
  POSIX remoto. Cerrar un canal SSH no garantiza terminar el proceso remoto.
- S3 no anuncia rename; FTPS no garantiza colisiones atómicas. La consistencia,
  permisos y operaciones disponibles dependen del servidor.
- Credenciales: `env:NOMBRE` o `keyring:servicio/usuario`. Las tools consumidoras
  resuelven los valores en ejecución. `store_credential` recibe otra referencia,
  no una contraseña literal. Se enmascaran valores resueltos en las respuestas.

## Dependencias y pruebas

El núcleo usa la biblioteca estándar y las dependencias existentes del proyecto.
Para instalar los adaptadores opcionales:

```bash
.venv/bin/python -m pip install -e '.[system]'
```

| Dependencia | Capacidad |
| --- | --- |
| psutil | Inventario y control avanzado de procesos y memoria |
| paramiko | SSH/SFTP |
| boto3 | S3 |
| keyring | Almacén de credenciales del sistema |
| cryptography | AES-GCM, firmas y certificados |
| jsonschema | Validación de JSON Schema con referencias locales |
| PyYAML / tomli-w | YAML y escritura TOML |

Los binarios nativos (CUPS, gestores de servicios, utilidades de portapapeles,
gestores de paquetes, etc.) se detectan; no se instalan implícitamente. Los extras
de prueba se han instalado fuera de `.venv` para validar sin cambiar el entorno
existente. Las funciones específicas de Windows/Linux usan pruebas de adaptador
simuladas; no se han ejecutado acciones administrativas reales sobre esos equipos
ni operaciones contra servidores remotos de producción.

```bash
.venv/bin/python -m pytest -q
```

Las pruebas usan temporales, procesos locales, HTTP en localhost, un modelo
simulado y mocks de APIs nativas. Cubren flujo por el motor RPA, selección de
tools, colisiones, cambios concurrentes, recuperación, archivos malformados,
descargas reanudables, límites y redacción de credenciales. Los casos que necesitan
una dependencia opcional se omiten explícitamente cuando no está instalada.

## Extensión del catálogo

Cada módulo registra funciones con
`@register("Grupo", "system_nombre", Args, mutates=True, available=probe)`.
Los argumentos son Pydantic con `extra="forbid"`. `probe(executor)` devuelve
`None` cuando hay backend o un motivo de indisponibilidad. Los permisos y el
acceso al recurso se comprueban al ejecutar, no se infieren de tener el binario.

Una herramienta devuelve datos o lanza `ToolError(code, message, details=...)`.
El executor construye herramientas LangChain con `toolset/toolUtils.py`, valida,
redacta, registra recibos y normaliza el resultado. Los módulos no ejecutan
programas ni modifican el host al importarse.
