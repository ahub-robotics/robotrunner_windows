# Descargas con Chrome conectado por CDP

`browser_download(selector, path=None, timeout_seconds=90, overwrite=False,
strategy="auto")` mantiene la sesión existente y elige la ruta antes de actuar.
Para un enlace HTTP(S) directo a un archivo (CSV, imagen, PDF, etc.) guarda el
recurso con la sesión de Chrome, sin clic ni espera de un evento de descarga.
Resuelve la URL respecto a la base real del elemento, también en shadow roots
abiertos; rechaza selectores y referencias ambiguos en vez de adivinar una URL.
En páginas con frames, el `eval` del CLI no certifica el marco seleccionado:
la inspección automática se detiene. Usa `strategy="click"` para la acción en
ese marco o `browser_save_resource` con una URL absoluta previamente observada.
Un error al guardar el recurso no provoca un segundo GET ni un clic automático.
Devuelve ruta local verificada, nombre, tamaño, SHA-256 y `download_strategy`.

Para botones, `blob:` y acciones sin un enlace HTTP extraíble, observa la pestaña,
hace un clic y publica el archivo cuando Chrome confirma su finalización.
`strategy="click"` fuerza esta vía cuando la acción de la interfaz es necesaria;
también se conserva para enlaces con `onclick` o un nombre `download` personalizado.
La inspección detecta el atributo/propiedad `onclick`, pero no los listeners de
`addEventListener` ni los delegados en ancestros. Si un enlace requiere ejecutar
JavaScript al pulsarlo para generar el archivo, usa `strategy="click"`.
La inspección automática acepta CSS y `@e`; selectores propios del CLI como
`xpath=` requieren `strategy="click"` o un selector CSS observado equivalente.

Sin `path`, conserva el nombre y la extensión proporcionados por la descarga
o inferidos del recurso HTTP. Si `path`
es un directorio existente o termina en `/`, guarda una copia con ese mismo
nombre en el directorio. Un nombre de archivo completo solicita renombrar la
copia, sin convertir su formato. En la vía de clic, `browser_path` identifica el archivo original,
que se conserva para que Abrir/Mostrar en carpeta del historial de Chrome siga
funcionando. Los originales se conservan en el directorio temporal indicado;
las copias solicitadas permanecen en su destino.

Para una acción separada: `browser_download_prepare`, acción, y
`browser_download_wait`. `browser_wait_download` es el mismo adaptador.
Tras un timeout con GUID, usar la espera para reanudar: nunca repetir automáticamente
el clic. Sin GUID, inspeccionar la pestaña y el resultado de la acción antes de
otra espera. La ruta de recurso no crea una observación pendiente, por lo que
`browser_download_wait` no recupera un GET fallido. Un destino ocupado de una
descarga por eventos puede corregirse pasando otra ruta a la espera. La
observación pendiente vive en este proceso; sus archivos se conservan en el
directorio temporal indicado si se interrumpe. `browser_download_cancel` deja de
observar y conserva los archivos; no revierte la acción ni cancela la transferencia.

El adaptador conecta al endpoint real de la sesión (`get cdp-url`), acepta solo
endpoints loopback y correlaciona eventos del frame de la pestaña por GUID. Usa
un directorio temporal exclusivo y comprueba un archivo regular y su tamaño;
Solo acepta `filePath` del evento completado si identifica un archivo directo
dentro de ese staging; rechaza rutas exteriores y enlaces simbólicos. Cuando
Chrome no comunica `filePath`, utiliza su nombre sugerido únicamente si no hay
otra descarga con ese nombre. Un túnel local a un navegador remoto no entrega
éxito si el archivo no existe en ese staging.
La publicación es atómica y no sobrescribe salvo petición explícita.

Durante la observación se establece `Browser.setDownloadBehavior=allow`, que
conserva los nombres elegidos por Chrome. El GUID sirve solo para correlacionar
eventos; no se usa como nombre de archivo ni se añade una extensión `.saved`.
Al terminar, fallar, agotar la espera o cancelar se
restaura `default`, sin modificar las preferencias persistidas de Chrome. CDP
no permite consultar el override previo: no combinar con otro cliente que
configure descargas simultáneamente en ese contexto. Otros tabs del mismo
contexto pueden descargar al staging durante ese intervalo; esos archivos no
se seleccionan ni se borran. Los adaptadores de este proceso impiden observaciones
simultáneas sobre el mismo endpoint.

La observación sigue la pestaña, sus frames y las nuevas ventanas con un
`openerId`/`openerFrameId` atribuible a ella en el mismo contexto. Esto incluye
enlaces `target="_blank"` como el de RPA Challenge, aunque la ventana se cierre
antes de completar la descarga. Excluye pestañas ajenas y ventanas preexistentes.
Una espera
sin preparación y sin ruta conserva la consulta de estado del CLI, marcada como
`local_verified=false` y sin correlación con la acción actual. Para guardar un
archivo desde un proveedor remoto debe usarse la API de artefactos del proveedor.

Prueba real aislada (no usa el perfil personal):
`python scripts/check_browser_download.py`.

## Recursos que se abren como imagen o documento

Un enlace a una imagen o PDF puede abrir el recurso en la pestaña actual o en
otra pestaña sin iniciar una descarga. En ese caso no existe un evento
`Browser.downloadWillBegin`: esperar una descarga no guardará ese archivo.
Cuando la observación detecta un recurso inline atribuible al clic, devuelve
`state="resource_opened"` y `inline_resource` con la URL y el tipo observado.
Cancela la observación con `browser_download_cancel` y guarda esa URL mediante
`browser_save_resource`; no repitas el clic ni intentes manejar el menú nativo
«Guardar como» con selectores DOM.

`browser_save_resource(url, path=None, timeout_seconds=90, max_bytes=67108864,
overwrite=False, expected_mime_type=None)` realiza una petición GET desde el
contexto activo de Chrome y guarda la respuesta localmente. Usa una URL HTTP(S)
ya observada en el enlace o la pestaña. Las cookies permanecen dentro del
navegador; no se copian a la conversación. La herramienta no navega, no pulsa
controles ni envía formularios. Si existe una observación de descarga pendiente,
debe cerrarse antes con `browser_download_cancel`.

La respuesta incluye `path`, `filename`, `bytes`, `sha256`, `content_type`,
`http_status`, `requested_url`, `completed` y `local_verified`. El nombre se
obtiene de `Content-Disposition` o de la URL y el tipo MIME, conservando una
extensión coherente. Un directorio de destino conserva ese nombre; una ruta
completa solicita el nombre indicado. La publicación es atómica y evita
sobrescribir archivos salvo `overwrite=True`. Rechaza HTML de error/login,
respuestas HTTP no satisfactorias, tipos incompatibles y archivos que superan
el límite de bytes. `expected_mime_type` permite exigir el formato observado.
`action_dispatched=false` indica que no se pulsó un control;
`resource_request_dispatched=true` indica que se intentó el GET, incluso si su
respuesta falló. No se repite automáticamente una petición que puede haber
consumido una URL de un solo uso.

La lectura utiliza `Network.loadNetworkResource` y el stream `IO` del
[protocolo CDP](https://raw.githubusercontent.com/ChromeDevTools/devtools-protocol/master/json/browser_protocol.json).
`requested_url` identifica la URL solicitada; no afirma conocer la URL final
de una redirección. Si hay una política `allowed_domains` restrictiva, esta vía
se rechaza porque no puede comprobar cada redirección antes de seguirla. En
ese caso se conserva el flujo del navegador que aplica dicha política.

Para un enlace público HTTP también puede planificarse una descarga con
`system_download_file`. Para acciones que generan adjuntos o blobs, se mantiene
el flujo de `browser_download` por eventos.

Prueba de recursos inline con servidor HTTP y Chrome aislados:

```bash
.venv/bin/python scripts/check_browser_resources.py
```

Para añadir las dos facturas públicas y la plantilla del reto OCR:

```bash
.venv/bin/python scripts/check_browser_resources.py --live-samples --output-dir runs/resource-verification
```

La prueba conserva archivos y `report.json`, y no pulsa START ni sube archivos.
La fixture comprueba PNG, PDF, nombres Unicode, cookies HttpOnly, respuestas de
login/error, límites de tamaño, colisiones y recuperación de una imagen abierta
en otra pestaña.
