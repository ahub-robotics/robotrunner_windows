# Estado del proyecto y validación

El sistema trabaja con **agentes, sus herramientas y conexiones**. El planificador
recibe una solicitud en lenguaje natural, asigna objetivos a los especialistas y
declara los datos que deben intercambiar. Cada agente decide cómo utilizar sus
herramientas para resolver su parte.

## Qué está implementado

| Componente | Estado |
| --- | --- |
| Browser y Excel | Factorías y adaptadores reutilizables con sus toolsets existentes |
| Configuración | Conexiones por instancia; Browser conserva CDP y Excel su directorio de trabajo |
| Registro | Agentes, conexiones y factorías; catálogo de esquema 2 |
| Entrada | Lenguaje natural; parámetros extraídos en `plan.task_data` |
| Descubrimiento | Selección de agentes y conexiones por solicitud, con ampliación acotada |
| Plan | Objetivos con agente, conexión, entradas, contratos de datos y resultado esperado |
| Validación | Identificadores, conexiones, referencias y contratos; revisión semántica del flujo antes de ejecutar |
| Resultados | Aceptados, rechazados, no verificables, fallos técnicos omitidos y pendientes; motivos y evidencias separados |
| Motor | Ejecución secuencial de objetivos y transacciones, con resolución de entradas y sesiones reutilizadas |
| Persistencia | Planificación, preguntas, respuestas con procedencia, intentos, resultados por elemento y checkpoints versionados en SQLite |
| Verificación | Comprobadores instalados o un segundo agente con observaciones nuevas de solo lectura |
| Recuperación | Dos recuperaciones adicionales por paso, reconciliación de efectos inciertos y suspensión de dependencias compartidas |
| Control | Modos autónomo y asistido, preguntas, respuestas, consulta, pausa, cancelación y reanudación |
| Ejemplos | Se conservan los escenarios de facturas, pedidos, informe y resumen |

El selector recibe un índice breve; el generador recibe los agentes y conexiones
seleccionados. Normalmente se hacen tres llamadas al modelo: selección, generación
y revisión semántica. La revisión contrasta la solicitud y el plan, la unidad de
trabajo, el orden de preparación del destino y la persistencia por elemento.
Si detecta discrepancias, permite una generación corregida y una nueva revisión;
si persisten, devuelve `PlanningSemanticError` antes de ejecutar aplicaciones.
Es una evaluación del modelo, no una garantía absoluta de interpretación correcta.
Una ampliación del catálogo añade dos llamadas. Los errores de formato, referencias
y contratos comparten un único reintento adicional por solicitud. Una ampliación
que confirma solo los componentes existentes permite reconsiderar su uso dentro
del presupuesto existente, sin inventar agentes. Con una ampliación como máximo,
el límite combinado es ocho llamadas. Ninguna de esas fases abre aplicaciones.

Los pasos contienen `id`, `agent_id`, `connection_id`, `instruction`, `inputs`,
`input_contract`, `output_contract`, `save_as`, `expected_result` y la declaración
opcional `business_outcomes`. El modelo
`RPAPlan` conserva las fases INIT, GET_TRANSACTION_DATA y PROCESS_TRANSACTION.
El planificador define la unidad de trabajo; el motor controla la iteración.
Los planes guardados deben ajustarse a este esquema; los campos retirados se rechazan.

El motor ejecuta INIT una vez, registra la colección completa con claves únicas y
procesa sus elementos por separado. Sin transacciones, ejecuta el procesamiento una
sola vez. El formato de respuesta cambia por objetivo mientras se reutiliza la sesión.
La conexión CDP y los directorios siguen en la configuración de las conexiones.

Para recopilar registros independientes, INIT prepara el archivo de destino y
descubre referencias estables; PROCESS_TRANSACTION extrae y guarda un solo registro
antes de avanzar al siguiente. No se trasladan el bucle ni todas las escrituras a
un único objetivo del especialista. El catálogo mantiene los cuatro escenarios
tradicionales, sin añadir un ejemplo del sitio web de la tarea de depuración.

Los fallos devuelven un diagnóstico estructurado con fase, paso, agente, elemento,
progreso, motivo de verificación y errores concretos de herramientas. Los resultados
provisionales permanecen en la invocación y no se publican como verificados. La
consola de `main.py` presenta ese diagnóstico en texto; la CLI conserva JSON.

Las excepciones son genéricas y reutilizables por otros automatismos. El motor
separa resultados de negocio de incidencias técnicas y controla sus rutas. Los
adaptadores aportan la semántica confiable de los efectos de sus herramientas;
el planificador no recibe un catálogo adicional de capacidades. Un rechazo
demostrado cierra el elemento sin ejecutar su escritura válida. La insuficiencia
de datos abre una pregunta en modo asistido y se registra como no verificable en
modo autónomo. Una lectura fallida se trata como incidencia técnica.

La ejecución se registra antes de disponer de un plan. El modo se conserva al
reanudar, igual que los intentos, preguntas, respuestas, cursores y salidas de cada
elemento. Los elementos aparcados no impiden avanzar a otros independientes. Las
respuestas humanas conservan procedencia y alcance, sin sustituir silenciosamente
los criterios originales. Las ejecuciones antiguas mantienen su política de parada.

Por defecto, un segundo agente verifica el resultado usando herramientas de lectura.
Excel se comprueba en una sesión nueva de solo lectura sobre los archivos permitidos;
Browser se observa en la página actual. Es una evaluación asistida por modelo basada
en evidencia, no una prueba universal de corrección. Si falta evidencia, la ejecución
queda en `needs_review`. Los verificadores deterministas instalados pueden comprobar
postcondiciones concretas, como reabrir un libro y comparar los valores esperados.

SQLite conserva el progreso aunque el plan use `storage="memory"`: ese valor describe
la colección materializada que entrega el productor. Los backends transaccionales
`excel` y `queue` todavía se rechazan. Un bloqueo coordina las ejecuciones de la misma
base SQLite; no bloquea aplicaciones compartidas por otras bases, procesos o personas.

## Qué queda, en orden

1. **Validación con aplicaciones y modelos reales.** Evaluar solicitudes nuevas,
   observaciones incompletas y recuperación sobre los escenarios admitidos.
2. **Recuperación más amplia.** Añadir adaptadores y comprobaciones de efectos para
   nuevos especialistas. Siguen pendientes compensaciones de escrituras parciales,
   observación web entre páginas y descubrimiento incremental de candidatos.
3. **Primer equipo multiagente.** Tareas hijas y resultados persistentes, conservando
   avances verificados si falla un miembro.
4. **Concurrencia y supervisor.** Bloqueos/leases por recurso, límites compartidos,
   cambios externos y revisiones de plan acotadas.
5. **Nuevos especialistas.** Files y Database, después Email y Desktop, usando el
   mismo registro. Posteriormente, eventos y workers remotos.

La primera entrega cubre un coordinador local y ejecución secuencial con Browser y
Excel. Equipos, planificación dinámica, workers paralelos y bloqueos por recurso
compartido siguen pendientes. La recuperación automática exige evidencia del estado
real; guardar un checkpoint por sí solo no garantiza efectos externos exactamente una vez.

## Cómo validar lo implementado

La prueba de inferencia debe recibir un objetivo de negocio sin instrucciones de
orquestación. `main.py` contiene la búsqueda, los filtros, los campos y el destino;
no pide crear primero el Excel, procesar por transacciones, guardar antes del siguiente
elemento ni gestionar reintentos. Esas decisiones corresponden al sistema.

```bash
python -m scripts.validate_goal_planning
```

Esta comprobación llama al modelo real con `main.REQUEST` sin ampliarlo y pasa por
`engine.run(..., max_steps=0)`. Conserva la petición, las decisiones reales del modelo,
el plan, las comprobaciones posteriores y SQLite en `tests/reports/goal_only_planning/`.
Los criterios de evaluación no se añaden al prompt. Comprueba que el plan deduce
unidades independientes, preparación del destino, colección completa, lectura y
escritura por elemento y rutas de rechazo o datos ausentes. Los filtros y campos
concretos también deben revisarse en el plan guardado. El perfil de comprobación
se aplica a exportaciones de registros independientes, no a informes agregados.

No ejecuta Browser ni Excel: acredita la planificación observada en ese ensayo,
no una navegación o extracción real. Las pruebas con respuestas simuladas solo
verifican contratos, protocolo y transmisión de la solicitud; no acreditan la
capacidad del modelo para deducir el flujo. `validate_runtime` usa un plan escrito
en la prueba para comprobar recuperación y persistencia, y tampoco evalúa esa inferencia.

El ensayo `goal_only_7aa14ef6858f444c92c88bf0207f5139`, del 14 de noviembre de 2026,
pasó las ocho comprobaciones posteriores con `openai/gpt-6-luna` en 40,14 segundos.
Usó tres llamadas reales: selección, generación y revisión sin discrepancias.
La solicitud original quedó intacta. El plan dedujo preparación de Excel, colección
de referencias por URL, extracción/validación individual y guardado verificado de
cada fila; declaró `rejected` y `unverifiable` en la validación del anuncio.
La revisión del plan guardado confirmó Audi Q7, Madrid, precio inclusivo entre
25.000 y 30.000 EUR, kilometraje estrictamente inferior a 200.000 y los cinco
campos solicitados. La URL adicional sirve de clave de seguimiento.
El [informe con las decisiones reales y el plan](../tests/reports/goal_only_planning/goal_only_7aa14ef6858f444c92c88bf0207f5139.json)
registra cero invocaciones a especialistas: esta evidencia se limita a planificación.

Se conservaron también los seis ensayos fallidos anteriores a las correcciones.
Expusieron confusiones entre el contrato accepted y el sobre del motor, entre
ausencia de datos y errores técnicos, peticiones redundantes de catálogo y errores
de referencias/protocolo. Las correcciones son generales: explicitan los contratos
del runtime y permiten al modelo una corrección acotada compartida de formato o
contratos; no añaden un ejemplo de este sitio ni cambian la petición de evaluación.

Validación anterior a la gestión genérica de excepciones, tras añadir la revisión semántica, los diagnósticos y las
referencias Unicode: **609 pruebas superadas en 10,74 segundos**. Incluyen el
orden de guardado por elemento, conservación de la primera fila ante un fallo
posterior, reanudación sin repetir escrituras y explicación de errores en consola.
El 14 de noviembre de 2026 se comprobó además la planificación con el modelo
configurado (`openai/gpt-6-luna` a través de OpenRouter), sin ejecutar aplicaciones.
El plan final aprobado contiene INIT con Excel y Browser, transacciones por URL y
procesamiento Browser → Excel por elemento. El revisor exigió concretar la señal
observable de fin de búsqueda y aprobó el plan después de una corrección.
Esta comprobación valida ese plan generado; no acredita la extracción real del sitio
ni el funcionamiento del verificador sobre una búsqueda multipágina.

Las comprobaciones ejecutables de Excel y recuperación del motor previamente devolvieron
`passed`. La prueba de interrupción confirmó dos procesos, dos escrituras de filas,
una creación del libro y cero duplicados. Las pruebas offline no ejecutan un
proveedor de modelos ni un navegador real.

Desde la raíz, con las dependencias del proyecto instaladas:

```bash
python -m pytest -q
python -m scripts.validate_system
python -m scripts.validate_runtime
```

La suite es offline: simula modelos y navegador y utiliza Excel reales temporales.
Comprueba herramientas, importaciones sin efectos, sesiones, privacidad, contratos,
aislamiento entre solicitudes, filtrado, ampliación y los cuatro ejemplos.
La recuperación del planificador se comprueba con el parser real y generación
simulada: incluye `plan.discovery_request: null`, JSON incorrecto, ausencia de
respuesta estructurada, el límite de una corrección y la validación del plan corregido.
La revisión semántica se prueba con planes que agrupan toda la extracción,
preparan tarde el destino o no guardan por unidad. Se verifica la corrección acotada,
el rechazo si persiste el problema y la conservación del modo único para agregados.
Validación y ejecución comparten un parser que acepta campos como `año`,
`kilómetros` y `descripción`, sin permitir índices, expresiones ni atributos Python.
La verificación y la recuperación usan respuestas cerradas separadas de los recibos
internos. Las pruebas capturan el `response_format` real que construyen LangChain y
`ChatOpenRouter` y comprueban objetos sin propiedades adicionales y campos obligatorios.
También comprueban lecturas de Excel temporal, rechazo de candidatos inválidos y
conservación de contratos con campos opcionales o datos JSON variables. Estas pruebas
simulan la generación del modelo; no llaman a OpenRouter ni a sus proveedores.
El informe JUnit se guarda en `tests/reports/junit.xml`.

`validate_system` utiliza directamente las herramientas existentes de Excel:
crea un libro temporal, escribe un rango, actualiza una celda, guarda y cierra.
Después reabre el archivo independientemente y comprueba los valores persistidos.
Debe devolver `status: passed` y `records: 1`. Elimina sus archivos al terminar.

`validate_runtime` comprueba el recorrido del motor con Browser y modelo simulados
y un archivo Excel real temporal. Un proceso termina mediante `os._exit(77)` tras
guardar el primer registro; otro proceso reabre el estado y continúa. La comprobación
exige dos registros finales sin duplicados. Es evidencia de recuperación para ese
escenario controlado, no una validación de la navegación o del modelo real.

Para comprobar solo el motor y sus fronteras de recuperación:

```bash
python -m pytest tests/test_runtime_*.py -q
```

## Ejecutar una tarea real

Con las credenciales del proveedor en el entorno o `.env`:

```bash
python -m scripts.run_task "Crea un libro llamado prueba.xlsx en el escritorio, con columnas ID y Valor, y guarda una fila con ID a y Valor 25."
```

La salida incluye `run_id`. Se utiliza la misma base y configuración al reanudar:

```bash
python -m scripts.run_task --status RUN_ID
python -m scripts.run_task --resume RUN_ID
python -m scripts.run_task --pause RUN_ID
python -m scripts.run_task --cancel RUN_ID
python -m scripts.run_task --questions RUN_ID
python -m scripts.run_task --answer RUN_ID --question-id QUESTION_ID --answer-json '{"value": 25}'
python -m scripts.run_task --resume RUN_ID
```

`--db` selecciona la base (por defecto `.rpa/runs.sqlite3`), `--cdp` la conexión del
navegador, `--base-dir` el directorio Excel y `--model` el modelo. `--max-steps N`
pausa antes de despachar más de N objetivos. Consultar estado, pausar o cancelar
no crea un modelo; tampoco consultar preguntas o responderlas. `--mode assisted`
habilita consultas en una ejecución nueva; el predeterminado es `autonomous`.
La respuesta se limita a su elemento salvo `--global-answer` explícito. Responder
guarda el dato; `--resume` continúa el trabajo habilitado. La pausa y cancelación se aplican en la siguiente frontera
persistida; cancelar no deshace efectos ya enviados ni elimina su incertidumbre.
La [guía del motor](../runtime/README.md) detalla la API, los estados y los límites.

Para comprobar solo planificación y descubrimiento:

```bash
python -m pytest tests/test_agent_discovery.py tests/test_objective_planning.py tests/test_catalog_discovery.py -q
```

Para comprobar las herramientas originales y los adaptadores:

```bash
python -m pytest tests/test_browser_compat.py tests/test_browser_sessions.py tests/test_excel_core.py tests/test_excel_workbooks.py tests/test_reusable_agents.py -q
```

### Navegador real

Con `agent-browser` instalado y un navegador accesible mediante CDP:

```bash
python -m scripts.validate_system --mode browser --cdp 9222 --url https://example.com/
```

Este modo navega la sesión indicada, obtiene URL, título y texto, y comprueba que
la URL corresponde al destino y permanece estable. No cierra el navegador externo.
Un error de conexión, respuesta truncada o destino cambiado produce un error.
No comprueba autenticación, cookies ni interacciones complejas.

### Planificador real

Con las credenciales del proveedor en el entorno o `.env`:

```bash
python -m scripts.validate_system --mode planner --request "Prepara un libro nuevo llamado prueba.xlsx con columnas ID y Valor en el escritorio."
```

Hace llamadas reales al modelo y consume su cuota. Imprime la selección de agentes
y conexiones y el plan validado; no ejecuta el plan. Se puede elegir el modelo con
`--model`. Las pruebas offline no demuestran la calidad semántica de un proveedor.

| Solicitud de evaluación | Qué comprobar |
| --- | --- |
| Revisar hojas y tamaño de un libro | Un objetivo Excel con ruta de entrada y salida de metadatos |
| Leer una página web | Un objetivo Browser con datos de la URL solicitada |
| Extraer datos de web y guardarlos en Excel | Ambos agentes y contratos compatibles entre sus resultados |
| Actualizar cada registro por clave | Colección previa, transacción por unidad y trabajo de un solo item en cada paso |
| Calcular un resumen global | Ejecución única con un objetivo Excel que puede leer, calcular y guardar |
| Usar una aplicación no instalada | Error explícito o falta de cobertura; ningún agente o acceso inventado |

Comprobar que el plan respeta cada restricción del usuario además de pasar el
validador. Registrar solicitud, modelo, selección, plan, latencia y errores permite
comparar versiones. Los casos de evaluación no deben añadirse al prompt como ejemplos.
