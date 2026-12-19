# Selección de archivos verificados

`browser_upload_verified(selector, path, expected_sha256, guard_id=None, timeout_seconds=90,
max_bytes=67108864)` verifica los bytes de un archivo local y selecciona una
copia privada en el campo de archivo observado. `expected_sha256` es el digest
real de 64 caracteres devuelto por la validación; una ruta no es un hash.
En un flujo protegido, pasa también el `guard_id` obtenido al proteger su estado.
Se comprueba antes de preparar la copia y antes de seleccionar el archivo. Un
cambio de pestaña, documento o condición protegida detiene la selección.

La herramienta rechaza enlaces simbólicos, archivos no regulares, cambios
durante la lectura, tamaños excesivos y hashes diferentes antes de seleccionar
un archivo. Copia los bytes verificados en un directorio privado, conserva el
nombre y deja la copia en modo de solo lectura. Así, un cambio posterior del
archivo original no cambia los bytes entregados al navegador.

Ejecuta una única selección; no repite ni hace un envío adicional. Un campo
`input[type=file]` oculto puede ser válido para la selección mediante CDP: su
tamaño visual por sí solo no acredita que el proceso de negocio esté preparado.
Comprueba primero el estado real de la aplicación y la tabla correspondiente.

El resultado devuelve `source_path`, `upload_path`, `filename`, `sha256`,
`bytes`, `local_verified`, `selection_dispatched` y `selection_confirmed`.
`selection_dispatched=true` incluye respuestas inciertas que podrían haber
seleccionado el archivo. `selection_confirmed=true` confirma la respuesta de la
herramienta de selección, no la aceptación por parte del servidor.
`application_verified` permanece en `false`: el agente debe observar la
respuesta del sitio antes de afirmar que la operación terminó.

Tras intentar la selección, la copia se conserva en `retained_directory`,
también si falla o vence el plazo. Chrome o el JavaScript del sitio pueden leer
el objeto `File` de manera diferida. No borres esa copia hasta que la operación
esté confirmada y el campo deje de utilizarla. Los errores anteriores a la
selección eliminan su copia temporal y dejan intacto el original.
