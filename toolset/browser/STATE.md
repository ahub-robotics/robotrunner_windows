# Conservar el estado de una aplicación entre tareas

Después de iniciar una operación que depende del documento actual, usa
`browser_protect_state(checks=[...])`. Guarda el `guard_id` devuelto junto con
el `tab_id` en los resultados y las entradas de las tareas posteriores.

Una condición observada puede ser `{"selector":"#status","text":"In Progress"}`
o `{"selector":"#run","attribute":"data-run-id","value":"identificador observado"}`.
Los selectores son CSS, únicos, y las condiciones persistentes deben mantenerse
durante la paginación. No uses como condición persistente las filas visibles si
van a cambiar al pasar de página.

La protección conserva la identidad del navegador, la pestaña y el documento,
y comprueba las condiciones de la aplicación. Las órdenes directas de navegar,
volver, recargar o cerrar la pestaña protegida se rechazan antes de ejecutarse.
Las interacciones de la aplicación, como paginar, se comprueban antes y después;
si una interacción o un cliente externo cambia el documento, la protección lo
detecta, pero no deshace la acción. Las lecturas y capturas siguen disponibles
para diagnosticar el estado real.

`browser_check_state(guard_id, checks=[...])` comprueba la identidad y permite
añadir condiciones para ese momento, por ejemplo los IDs de la última página
justo antes de subir el CSV. Volver a la misma URL o al mismo número de página
no demuestra que sigan siendo los mismos datos.

Descarga las URLs ya observadas con `browser_save_resource` sin abrirlas en la
pestaña de la aplicación. Esta herramienta comprueba la protección activa antes
de solicitar el archivo. No hace falta navegar para guardar la imagen o el PDF.

Para enviar un archivo validado, usa `browser_upload_verified` con `guard_id`,
la ruta y el `expected_sha256` real del validador. La selección es una transición
final: tras intentarla, la protección impide una segunda selección y permite
observar la respuesta del sitio. Un timeout no autoriza repetir el envío.

`browser_release_state(guard_id, reason)` termina la protección después de
documentar el resultado o abandonar el flujo. No debe utilizarse para continuar
con datos de un documento que ya cambió. La protección vive en este proceso:
un guard_id de un proceso anterior no puede reconstruir el estado de la web.

Verificación reproducible, con servidor local y Chrome aislado:

```bash
.venv/bin/python scripts/check_browser_stateful_workflow.py
```
