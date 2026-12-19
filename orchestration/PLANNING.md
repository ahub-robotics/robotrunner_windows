# Validación y corrección de planes

La primera respuesta del planificador usa la herramienta estructurada `Plan`.
El adaptador `PlannerChatOpenRouter` conserva los `$defs` y `$ref` recursivos al
enviar su esquema. Para las herramientas registradas `Plan` y `PlanPatch`, pide
`strict=true` y desactiva llamadas paralelas. La representación enviada declara
todas las propiedades como obligatorias y elimina las anotaciones `default`;
conserva tipos, restricciones y objetos cerrados. El modelo Pydantic original
sigue validando estructura, contratos de salida, referencias y ámbitos.

Si una propuesta se rechaza, la sesión conserva el borrador y expone únicamente
`PlanPatch` en la siguiente llamada. El modelo recibe el hash de la base, errores
y rutas actuales de tareas. Propone operaciones `add`, `remove`, `replace` o
`test`, con JSON Pointer. Los escalares usan `value` nativo; objetos y arrays usan
`value_json` como texto JSON. El otro campo queda en `null`; para `remove`, ambos
quedan en `null`. El servicio no inventa
correcciones ni cambia el objetivo para aceptar una propuesta.

El parche exige el hash de la base vigente y se aplica a una copia. Si alguna
operación falla, no se aplica ninguna. Si se aplica pero el candidato continúa
siendo inválido, ese candidato es la base del próximo intento. Cada candidato
se valida como un `Plan` completo antes de poder ejecutarse. Los parches no
garantizan por sí solos que se cumplan todos los requisitos de negocio.
También se rechazan parches que eliminen tareas con ID válido único, entradas
identificables o exportaciones no nulas de casos identificables. Corregir una
referencia requiere conservar esos datos, no anularlos para pasar la validación.

El presupuesto no cambia: `max_validation_retries=2` permite una propuesta
inicial y dos correcciones. Los errores del parche también consumen el
presupuesto. En `planner_attempts.jsonl`, `repair_applied` registra el candidato
pendiente de validación; sólo `accepted` acredita la aceptación del plan.

Comprobaciones opcionales con el modelo configurado, sin ejecutar el navegador
ni los agentes especialistas (realizan llamadas a la API):

```bash
.venv/bin/python scripts/check_ocr_planning.py
.venv/bin/python scripts/check_ocr_planning.py --replay-run tests/runs/ID_DE_EJECUCION
```

La segunda orden toma el primer borrador rechazado y emplea el presupuesto de
corrección de una sesión de comprobación nueva. Conserva intacta la ejecución
original. Los informes de planificación no prueban la ejecución del reto OCR.
