# Diseño del sistema extensible de automatización multiagente

Fecha: 13 de noviembre de 2026. Versión de diseño: 2.0.

El sistema transforma una petición del usuario en resultados comprobables sobre aplicaciones y datos. BrowserAgent y ExcelAgent son los dos primeros especialistas de una plataforma extensible a bases de datos, escritorio, correo, archivos, aplicaciones de negocio y tareas de análisis o desarrollo.

La arquitectura combina agentes autónomos y futura composición en equipos bajo un motor común. El motor conserva el control del trabajo, los recursos, los permisos, los presupuestos y los efectos externos; los modelos deciden estrategias dentro de ese marco.

El alcance es incorporar dominios y resolver tareas para las que existan acceso, herramientas y criterios de comprobación. Una dependencia ausente, una aplicación incompatible, un dato imprescindible desconocido o un efecto imposible de verificar son resultados que el sistema debe representar. No se promete resolver cualquier tarea imaginable ni inferir accesos inexistentes.

Este es el diseño objetivo para evolucionar [PROJECT.md](PROJECT.md). Los componentes propuestos no se consideran implementados por aparecer aquí. Los cuatro escenarios actuales del planificador —facturas, pedidos, informe y resumen— se conservan; los casos usados para evaluar extrapolación permanecen fuera de esos ejemplos.

## 1 Decisiones principales

1. Un motor de ejecución y un registro de extensiones para todo el sistema.
2. Planificación central por objetivos asignados a agentes que usan sus herramientas; futura composición en equipos.
3. Planes como grafos jerárquicos con dependencias, condiciones, colecciones y esperas explícitas.
4. El planificador y los supervisores proponen trabajo; el scheduler implementado en código decide su admisión y ejecución.
5. Los agentes eligen herramientas disponibles, pero todas sus llamadas pasan por el mismo broker de herramientas.
6. Contratos de datos, verificadores de efectos e identidades estables para las operaciones.
7. Checkpoints, diario de operaciones, almacén de trabajo y artefactos separados por responsabilidad.
8. Concurrencia controlada por recursos reales; un agente adicional no concede otro escritorio ni otro escritor sobre el mismo archivo.
9. Contexto limitado por tarea y memorias con procedencia, ámbito y vigencia.
10. Despliegue local en el Mac actual como primera etapa; workers compatibles con Windows y Linux mediante la misma interfaz.

La implementación propuesta mantiene Python, Pydantic, LangChain y LangGraph. LangChain permite combinar patrones de especialistas, routers y flujos propios; LangGraph permite componer subgrafos con fronteras de entrada y salida. El diseño del registro, los efectos y las políticas que sigue es propio de esta aplicación. [Patrones multiagente](https://docs.langchain.com/oss/python/langchain/multi-agent), [subgrafos](https://docs.langchain.com/oss/python/langgraph/use-subgraphs).

## 2 Estado actual del repositorio

| Pieza | Estado observado | Evolución necesaria |
| --- | --- | --- |
| Herramientas Browser y Excel | Catálogos y ejecutores reales en `toolset/` | Envolverlos en interfaces con recursos, políticas y recibos |
| BrowserAgent | Factoría, CDP, sesiones por ejecución y contratos de respuesta por objetivo | Coordinación de recursos entre workers y más escenarios de comprobación |
| ExcelAgent | Sesiones reutilizadas, comprobación independiente del archivo y recuperación por observación | Más escenarios reales y gestión de cambios externos |
| PlannerAgent | Solicitud natural, parámetros, selección de agentes/conexiones y objetivos con contratos; ampliación acotada | Ejecución, revisión y recuperación de planes |
| RPAPlan | Parámetros en task_data; cada paso asigna un objetivo a un agente con entradas, salidas y resultado esperado | Modelo general versionado para equipos, ramas y eventos |
| Registro | Agentes, factorías confiables, conexiones y catálogo público sin configuración privada | Workers y coordinación de recursos |
| Ejemplos del planificador | Cuatro escenarios tradicionales con catálogos ilustrativos conservados | Evaluación de generalización con proveedores reales |
| Grafo transaccional | Coordinador secuencial, INIT, colección y procesamiento por item; estado y operaciones en SQLite | Equipos, ramas, workers y supervisión dinámica |
| Dependencias y empaquetado | LangGraph declarado directamente; `runtime*` y `graphs*` incluidos | Evaluar actualizaciones y compatibilidad de proveedores |

Los agentes deciden cómo utilizar sus herramientas existentes para resolver cada objetivo. El registro describe agentes, factorías y conexiones; los contratos de datos se declaran en los pasos.

Los hitos 1 y 2 y el núcleo local secuencial del hito 3 están implementados. SQLite confirma cada resultado verificado junto con el siguiente checkpoint. LangGraph organiza la iteración; no mantiene un segundo checkpoint persistente que pueda contradecir al almacén. La CLI acepta lenguaje natural y permite consultar, pausar, cancelar y reanudar ejecuciones. La API y los límites concretos están en [runtime/README.md](../runtime/README.md).

La prueba `python -m scripts.validate_runtime` usa dos procesos, herramientas reales de Excel y Browser/modelo simulados: interrumpe el primero después del guardado y confirma que el segundo completa dos facturas sin repetir escrituras. Esta prueba usa un verificador determinista del escenario. La verificación y reconstrucción por defecto emplean agentes con herramientas limitadas a nuevas lecturas; son evaluaciones asistidas por modelo y pueden quedar inconclusas. La evaluación con navegador y proveedor reales sigue pendiente. Equipos, paralelismo, leases y políticas generales de recursos descritos más abajo siguen siendo evolución futura.

El filtrado usa un índice compacto de especialistas y conexiones compatibles. El generador recibe los componentes seleccionados y declara los contratos de sus objetivos en `RPAPlan`. Una solicitud puede ampliar el catálogo de agentes/conexiones una vez por defecto, con control de progreso y sin sustituir IDs inexistentes. Las pruebas y el orden de trabajo están resumidos en [ESTADO_Y_VALIDACION.md](ESTADO_Y_VALIDACION.md).

La entrada habitual del planificador es una solicitud en lenguaje natural. El modelo devuelve los parámetros extraídos dentro de `RPAPlan.task_data`, y los pasos los referencian mediante `task_data.<nombre>`. No se requiere preparar un contexto estructurado por tarea. `global_context` sigue disponible por compatibilidad como contexto externo, separado de esos parámetros y de la configuración privada de las conexiones.

## 3 Arquitectura general

```mermaid
flowchart TD
    U[Usuario o evento autorizado] --> I[Admisión de la tarea]
    I --> D[Descubrimiento de agentes y recursos]
    D --> P[Planificador]
    R[Registro de extensiones y contratos] --> D
    P --> V[Validación y compilación del plan]
    V --> S[Motor y scheduler]
    S --> X{Ejecución de acción}
    X --> A[Agente delegado]
    X --> T[Equipo multiagente]
    T --> S
    A --> B[Broker de herramientas]
    B --> W[Adaptadores y workers]
    W --> E[Validación y evidencias]
    E --> S
    S --> O[Resultados y artefactos]
    S --> Q[Replanificación acotada]
    Q --> V
    K[Estado persistente y diario de operaciones] <--> S
    K <--> B
```

El motor administra todas las acciones, incluidas las tareas hijas. El equipo no obtiene un canal alternativo para escribir en aplicaciones. La interfaz del usuario muestra el árbol de trabajo y puede consultar, pausar, reanudar o cancelar una ejecución.

Los componentes se separan por responsabilidad, no inicialmente por procesos o servicios de red. La primera versión será un monolito modular con un coordinador local. Los workers remotos se añaden cuando haya aplicaciones o recursos que lo requieran.

## 4 Cuatro decisiones independientes

| Dimensión | Valores o formas | Qué decide |
| --- | --- | --- |
| Inicio | Usuario, programación o evento | Por qué comienza una ejecución |
| Unidad de trabajo | Ejecución única o colección de unidades independientes | Qué tiene resultado y recuperación individual |
| Responsable de un objetivo | Agente o equipo | Quién resuelve un encargo concreto |
| Flujo de control | Dependencias, ramas, iteraciones, paralelismo y esperas | Cuándo puede comenzar cada acción |

Un correo puede iniciar una ejecución que procese varios pedidos. Cada pedido puede requerir un equipo cuyos agentes consulten y guarden datos utilizando sus herramientas. La clasificación transaccional no se deduce del número de agentes ni del mecanismo de inicio.

Para una fuente continua, el servicio de eventos deduplica entregas y crea ejecuciones finitas. Se definen ventanas o lotes cerrados cuando sea necesario. Un agente no permanece en un bucle ilimitado esperando correos.

Cada trigger define una clave de entrega, normalmente formada por conexión de origen, trigger e identificador estable del evento. Una restricción única y una transacción local vinculan esa clave a un solo `run_id`; las entregas repetidas recuperan ese run. La retención de claves cubre el periodo de redelivery configurado. Si no existe identidad estable, se define un cursor o una ventana y se declara la garantía limitada de deduplicación; un hash del contenido no distingue por sí solo dos eventos legítimos iguales. La misma clave con un contenido incompatible produce un conflicto, no una nueva ejecución silenciosa.

## 5 Agentes y herramientas

Se distinguen especialistas de aplicación, herramientas de acceso y roles de coordinación. Una tarea sencilla no necesita instanciar todos los roles ni introducir una llamada a un modelo para cada operación.

| Especialista | Responsabilidad | Herramientas o adaptadores posibles |
| --- | --- | --- |
| BrowserAgent | Navegación general y trabajo con páginas | API del sitio cuando exista, DOM, navegador y observación visual |
| ExcelAgent | Libros, tablas, fórmulas y resultados tabulares | Toolset actual de Excel; otros backends si sus límites lo exigen |
| DatabaseAgent | Inspección de esquema, consultas y cambios autorizados | Drivers por motor, SQL parametrizado, transacciones técnicas |
| DesktopAgent | Aplicaciones nativas sin integración suficiente | API nativa, accesibilidad, atajos y observación visual |
| EmailAgent | Búsqueda, lectura, adjuntos, borradores y envíos encargados | API del proveedor, IMAP/SMTP donde proceda |
| FilesAgent | Archivos, carpetas, formatos y transferencias | Operaciones de filesystem y parsers registrados |
| DocumentAgent | Lectura y producción de documentos | Parsers, OCR y generadores según formato |
| CodeAgent | Scripts, transformaciones y desarrollo | Entorno de ejecución aislado, pruebas y control de procesos |
| DataAgent | Comparaciones, validaciones y análisis | Cálculo determinista y herramientas de datos |
| Agentes de negocio | ERP, CRM, contabilidad u otros dominios | Reutilización de API, navegador o escritorio |

Las herramientas describen operaciones concretas y sus argumentos. Los agentes aportan razonamiento sobre una aplicación o dominio y deciden cómo usarlas. Un skill aporta procedimientos o conocimiento; no crea herramientas, conexiones ni permisos.

Un agente de ERP puede utilizar directamente un adaptador de navegador. No necesita pedirle cada clic a BrowserAgent. De forma similar, una suma puede ejecutarse con código sin pasar por un agente de análisis.

## 6 Objetivos y herramientas

### 6.1 Herramientas del agente

Cada especialista dispone de herramientas reales con argumentos definidos. El agente elige la secuencia adecuada según su objetivo y las observaciones. El motor actual registra intención y resultado mediante callbacks durables sobre esas herramientas. El broker con políticas generales de recursos y autorización sigue siendo una ampliación futura.

Ejemplo: insertar o actualizar una fila por clave, guardar el libro y volver a leer los valores. La implementación no se limita a devolver un texto de éxito.

### 6.2 Agente delegado

El agente recibe objetivo, entradas resueltas, conexión, herramientas permitidas, contrato de salida, criterios de aceptación y presupuesto. Decide las acciones durante la ejecución según las observaciones.

Tiene libertad para navegar, investigar o componer herramientas dentro del encargo. No puede cambiar el alcance autorizado, cerrar transacciones del motor ni crear subtareas ocultas. Si necesita otro especialista, solicita una subtarea al coordinador.

### 6.3 Equipo multiagente

Un equipo tiene un objetivo común, contratos de entrada y salida, miembros permitidos, un patrón de coordinación y límites. Sus tareas se ejecutan como hijos persistentes, visibles en el árbol de la ejecución.

El padre recibe un resultado normalizado del equipo. El runtime conserva el progreso y los efectos de cada miembro. El equipo no se implementa como una conversación opaca cuya única salida sea una conclusión textual.

## 7 Selección del ejecutor

El planificador usa los dominios y las conexiones de los especialistas para asignar objetivos:

1. Seleccionar los agentes y conexiones que cubran la solicitud.
2. Delimitar objetivos por aplicación, fase, unidad transaccional o intercambio de datos; declarar entradas, salidas y criterios de aceptación.
3. Dejar al especialista la elección de herramientas dentro del objetivo.
4. Incorporar equipos cuando exista ejecución de tareas hijas persistentes y convenga separar contextos o especialidades.
5. Representar como dependencia pendiente lo que no pueda realizarse con los recursos disponibles.

El motor conserva el control de dependencias, iteraciones y verificación. Cada especialista resuelve tareas nuevas utilizando sus herramientas existentes.

El validador comprueba disponibilidad, tipos, recursos, límites y alcance; no confunde esa validación con una prueba completa de que la estrategia sea óptima. Una elección inválida se devuelve para revisión acotada, sin inventar agentes ni accesos.

## 8 Patrones de equipos

| Patrón | Uso | Regla de cierre |
| --- | --- | --- |
| Pipeline | Un especialista produce datos que necesita otro | Todas las etapas necesarias verificadas |
| Paralelo con reunión | Consultas o análisis independientes | Unión explícita; no éxito global si falta una rama requerida |
| Supervisor y trabajadores | Las subtareas se descubren durante la investigación | Objetivo comprobado o condición de parada alcanzada |
| Productor y verificador | Un resultado necesita una revisión distinta | Postcondiciones comprobadas; el verificador no sustituye evidencia directa |
| Handoff | La interacción cambia de especialidad | Transferencia registrada con alcance, contexto y responsable actual |

El supervisor propone `SubtaskRequest`. El scheduler admite o rechaza la propuesta, asigna presupuesto y reserva recursos. Todas las tareas tienen `parent_run_id`, `child_run_id` y un identificador de nodo estable.

Los límites de equipo incluyen profundidad de delegación, hijos totales, concurrencia, turnos, llamadas a herramientas, tiempo, coste y replanificaciones. Los hijos consumen reservas del presupuesto del padre; no obtienen presupuestos nuevos ilimitados.

Un equipo dinámico usa únicamente miembros registrados y disponibles. Crear un rol temporal con instrucciones específicas no equivale a instalar un plugin nuevo ni otorgarle más permisos. No se requiere un debate entre modelos para una operación que ya puede comprobarse directamente.

Existen plantillas `TeamDefinition` registradas y propuestas `TeamSpec` limitadas a un run. Una composición nueva pasa por admisión: se validan miembros, conexiones por rol, contratos, dependencias, recursos, límites y ámbito. Después se persiste con ID y versión, y solo entonces puede referenciarla una `TeamAction`. Una propuesta no puede apuntar a un equipo inexistente ni introducir código o proveedores nuevos.

Los subgrafos de LangGraph permiten encapsular equipos con esquemas propios y convertir sus entradas y salidas en una frontera explícita. La integración usará nodos o wrappers visibles al runtime y espacios de checkpoint separados para hijos concurrentes. [Subgrafos de LangGraph](https://docs.langchain.com/oss/python/langgraph/use-subgraphs).

## 9 Contratos del sistema

Las definiciones serializables describen trabajo y disponibilidad. El código, clientes, ejecutores y sesiones vivos permanecen en el registro interno o en los workers.

| Contrato | Campos principales |
| --- | --- |
| `TaskRequest` | Objetivo, entradas, restricciones, criterios de aceptación, alcance autorizado, límites e inicio |
| `ExecutionPlan` | Versión, revisión, nodos, dependencias, contratos, catálogo utilizado y condiciones de finalización |
| `Run` | Identidad, petición, plan activo, estado, presupuesto, progreso y relaciones padre/hijo |
| `AgentDefinition` | ID y versión, descripción, dominios, conexiones, herramientas propias y factoría instalada |
| `ConnectionDefinition` | ID, tipo, configuración, worker compatible, referencias a credenciales y alcance |
| `SessionHandle` | Run, conexión, worker, sesión activa y receta de reconstrucción |
| `TeamDefinition` | Roles, miembros, patrón, conexiones por rol, contratos, límites y reglas de cierre |
| `TeamSpec` | Composición propuesta, run propietario, plantilla opcional, versión y resultado de admisión |
| `SubtaskRequest` | Padre y nodo, objetivo, ejecutor solicitado, entradas, contrato, recursos, alcance heredado y presupuesto solicitado |
| `DataRef` | Ámbito, productor, invocación, salida, ruta interna, versión, contrato y obligatoriedad |
| `ArtifactRef` | URI controlada, hash, formato, tamaño, versión, productor y ámbito de acceso |
| `EvidenceRef` | Fuente, observación o recibo, instante, recurso y postcondición comprobada |
| `OperationRecord` | Acción externa, identidad estable, huella de argumentos, intentos, estado y reconciliación |
| `ExecutionResult` | Estado técnico, resultado tipado o referencia, evidencias, operaciones y error estructurado |
| `VerificationResult` | `passed`, `failed` o `inconclusive`; postcondiciones comprobadas, evidencias y discrepancias |

Las factorías y verificadores son código instalado y confiable. El registro interno mantiene las factorías y el runtime recibe los verificadores correspondientes. Un plan no puede suministrar una ruta arbitraria de importación. Una verificación `inconclusive` no permite avanzar como éxito.

`connection_id` no identifica por sí solo un recurso ni una sesión. `excel_local` puede abrir varios archivos; `/datos/pedidos.xlsx` es un recurso, y el handle de un libro abierto es una sesión o parte de ella. El mismo recurso puede ser accesible a través de varios agentes y conexiones.

Los contratos de entrada expresan cardinalidad: escalar, registro, colección, archivo o tabla. Resolver una referencia existente no basta si entrega una lista a una operación que espera una fila.

Los esquemas se validan con Pydantic y se publican al modelo mediante un formato compatible con el proveedor elegido. Los esquemas dinámicos se limitan a un subconjunto validado; no se ejecutan validadores arbitrarios producidos por un modelo. Una referencia de contrato incluye versión y hash.

### 9.1 Referencias y visibilidad de resultados

`DataRef` identifica el ámbito de datos, el nodo productor, la invocación lógica, el nombre de salida, una ruta interna restringida y la versión esperada. Los ámbitos incluyen configuración, run, item actual, equipo y artefacto. La cardinalidad se comprueba contra el contrato del productor y el consumidor.

Cada item, rama e hijo conserva su espacio de salidas. Un paso ordinario no lee el estado interno de otro hijo: el padre recibe únicamente las salidas publicadas y verificadas mediante los bindings del equipo. Las cadenas heredadas `global_outputs`, `current_transaction.data` y `transaction_outputs` se traducen a estas referencias según el ámbito de ejecución.

Las ramas distinguen `not_selected`, `waiting`, `failed` y `succeeded`. Una condición desconocida o sin datos no equivale a `false`. Un `join` declara `all_required`, `selected_branches` o `allow_partial`, identifica productores y conserva el estado de cada resultado. La última política solo se admite si los criterios del encargo permiten resultados parciales. Una salida ausente falla salvo que el contrato la declare opcional y el flujo contemple esa ausencia; nunca se sustituye automáticamente por texto vacío.

## 10 Plan general y compatibilidad con RPA

El núcleo utiliza un grafo de dependencias con subgrafos y controles estructurados. Las dependencias ordinarias son acíclicas; las repeticiones se representan mediante nodos explícitos y acotados.

Los nodos de control incluyen:

- `action`: objetivo de un agente o equipo.
- `branch`: selecciona una rama según un resultado validado.
- `map`: aplica un subgrafo a una colección con identidad de item.
- `join`: reúne resultados y aplica una política de completitud.
- `wait`: espera un evento o información, con una condición y un plazo.
- `bounded_loop`: repite una estrategia con límite y criterio de progreso.
- `finish`: verifica los criterios globales y produce el resultado final.

Las condiciones se representan con predicados registrados o expresiones estructuradas restringidas. No se ejecuta `eval` sobre texto del plan. Cuando una decisión exige interpretación, un agente devuelve una categoría tipada y el motor aplica la rama correspondiente.

La evolución del modelo distinguirá tareas de agente y tareas de equipo. Compartirán identidad, dependencias, entradas, salidas, presupuesto y verificación. Las siguientes configuraciones ilustran esa evolución futura:

```json
{
  "agent_id": "browser",
  "connection_id": "orders_portal",
  "output_contract_id": "OrderStatus.v1"
}
```

```json
{
  "mode": "team",
  "team_id": "order_check.v1",
  "connections_by_role": {
    "database_reader": "orders_database",
    "portal_reader": "orders_portal"
  },
  "output_contract_id": "OrderCheck.v1"
}
```

Son ejemplos de forma, no recursos ya registrados. Un equipo necesita conexiones por rol; una única conexión obligatoria en la clase base limitaría la arquitectura.

El compilador de compatibilidad transforma el `RPAPlan` actual:

```text
INIT
  → colección validada y registrada, si existe transaction
  → reclamación determinista por el motor
  → subgrafo PROCESS_TRANSACTION por item
  → resumen y criterios globales
```

Sin transacciones, ejecuta INIT y PROCESS una vez. `get_transaction_data` sigue documentando la reclamación, pero no se interpreta como código ni se delega al LLM.

La versión heredada queda soportada durante la migración. Los ejemplos mantienen sus escenarios; un adaptador puede traducir sus estructuras a la nueva representación sin añadir el caso reservado de extrapolación.

## 11 Planificación y descubrimiento progresivos

La admisión registra la petición antes de empezar a planificar. Resuelve datos que ya existen en configuración o fuentes conectadas y pregunta solo por información imprescindible que no pueda obtenerse.

El descubrimiento devuelve primero agentes relevantes y después contratos y herramientas concretos. No se envía todo el catálogo de cada aplicación a todos los modelos. La búsqueda del catálogo reduce contexto; la validación posterior utiliza identificadores y versiones exactos.

El planificador produce objetivo, criterios verificables, unidad de trabajo, dependencias y ejecutores. Puede programar una acción de observación para resolver incertidumbre antes de decidir una estrategia. No necesita inventar detalles de una interfaz todavía no observada.

El validador comprueba:

1. Estructura y versiones admitidas.
2. Agentes, herramientas, conexiones y workers disponibles.
3. Compatibilidad de entradas, salidas y cardinalidad.
4. Referencias existentes, orden de dependencias y ámbito de datos.
5. Colecciones y claves estables; completitud requerida.
6. Recursos, autorizaciones, presupuestos y condiciones de finalización.
7. Verificadores necesarios para los efectos declarados.

Una replanificación produce una revisión con motivo, evidencias, nodos añadidos o sustituidos, dependencias afectadas y presupuesto restante. Conserva resultados completados que sigan siendo válidos y las identidades de efectos ya realizados. Si cambian datos de origen o supuestos, invalida explícitamente los resultados dependientes.

Invalidar un dato derivado no deshace una acción externa que ya lo utilizó. El historial de efectos es inmutable. La revisión identifica operaciones afectadas, reconcilia su estado y propone nuevas actualizaciones o compensaciones cuando correspondan; no vuelve a ejecutar automáticamente todos sus descendientes.

El run fija versiones de grafo, catálogo, contratos, adaptadores, prompts y configuración del modelo. Tras actualizar código, la reanudación exige compatibilidad comprobada o una migración explícita del estado. No se reconstruye una ejecución antigua con las definiciones más recientes de forma silenciosa. Las autorizaciones vigentes y sus revocaciones se vuelven a comprobar, aunque las versiones funcionales del run estén fijadas.

El número de revisiones es finito. Un intento repetido sin nueva evidencia termina con un estado explicable en vez de reiniciar indefinidamente la planificación.

## 12 Runtime y ejecución de herramientas

El runtime consta de scheduler, dispatcher, gestor de sesiones, gestor de recursos, verificador, servicio de recuperación y broker de herramientas.

El scheduler selecciona acciones listas por dependencias, presupuesto y recursos. El dispatcher resuelve su ruta de ejecución. Todas las herramientas, incluidas las lecturas, pasan por el broker y sus controles de acceso. Las mutaciones y otros efectos externos requieren además el diario completo de operaciones y reconciliación.

Una llamada sigue esta secuencia:

```text
Resolver entradas y conexión
  → comprobar alcance y precondiciones
  → reservar recursos
  → revalidar en el worker autorización y precondiciones vigentes
  → registrar operación antes de actuar
  → ejecutar el adaptador
  → observar el resultado real
  → validar contrato y postcondiciones
  → persistir recibos y estado
  → permitir el avance
```

En una acción delegada, cada tool call relevante pasa por esta secuencia. Registrar únicamente la llamada global al agente no permite recuperar un encargo que ya produjo algunos efectos antes de fallar.

El runtime no concede éxito solo porque el modelo responda que ha terminado. El verificador utiliza archivos reabiertos, valores consultados, IDs del proveedor, checksums, versiones o evidencia visual según el dominio. Una segunda opinión de un LLM puede ayudar a revisar contenido, pero no demuestra por sí sola una escritura externa.

La segunda validación ocurre inmediatamente antes del efecto, porque durante la espera de un recurso puede cambiar un archivo, una sesión o una autorización. Se utilizan escrituras condicionales por versión cuando el destino las soporte y observaciones nuevas en interacción gráfica. La comprobación no se presenta como atomicidad frente a actores externos cuando el destino no ofrece esa garantía.

### 12.1 Servicio de modelos

Un `ModelGateway` proporciona una interfaz común a los proveedores configurados. Selecciona modelos permitidos según necesidad de visión, uso de herramientas, salida estructurada, longitud de contexto, latencia y presupuesto. El planificador no necesita imponer el mismo modelo a todos los especialistas.

Las características se comprueban mediante pruebas de compatibilidad por proveedor y versión. La aplicación actual puede seguir usando OpenRouter; la interfaz permite incorporar modelos locales u otros proveedores. El gateway registra consumo y latencia, aplica límites y conserva la versión utilizada. Un fallback entre modelos está acotado por política y no repite efectos externos: solo recupera la llamada al modelo o devuelve el control al motor.

El contenido enviado respeta el alcance y las políticas de tratamiento de datos del despliegue. Las cachés, si se usan, se delimitan por usuario, configuración y versiones; no se reutiliza una observación externa como si siguiera vigente.

## 13 Conectores y workers

La selección del transporte prefiere, cuando son adecuados y están autorizados, API o conector, CLI documentada, DOM o accesibilidad y finalmente interacción visual. Cada alternativa debe satisfacer el mismo objetivo y sus comprobaciones.

Un adaptador convierte la herramienta nativa a los contratos internos. MCP es una posible frontera de integración para descubrir y llamar herramientas con esquemas; el broker sigue aplicando las políticas del sistema y verificando la fiabilidad del proveedor. Las descripciones de una herramienta no se consideran por sí solas prueba de sus efectos. [Herramientas MCP](https://modelcontextprotocol.io/specification/2026-07-28/server/tools).

Interfaz propuesta de plugin:

```text
manifest() → definición pública y versiones
check_connection(connection) → disponibilidad y restricciones
open_session(connection, run_context) → SessionHandle
execute(task, inputs, session, cancellation) → ExecutionResult
verify(result, acceptance) → VerificationResult
reconcile(operation_ref, session_ref) → estado del efecto
close_session(session) → liberación de recursos
```

El worker anuncia plataforma, aplicaciones, adaptadores y recursos disponibles. No se envía una tarea de una aplicación Windows a un Mac porque exista un agente con el mismo nombre.

Los workers remotos se incorporan mediante un registro autenticado y un canal cifrado con identidad verificable de ambas partes. Cada tarea recibida comprueba run, alcance y generación de lease. Anunciar servicios no basta para ser admitido. Las credenciales pueden revocarse y un worker desconectado no puede seguir aceptando nuevas acciones fuera de la vigencia concedida.

Para escritorio, cada acción usa observaciones recientes. Referencias a elementos, ventanas o coordenadas pertenecen a una observación concreta; se vuelven a obtener tras cambios relevantes. Para código, el worker limita filesystem, procesos, red y herramientas según el encargo. No se utiliza código generado como vía alternativa para evitar el broker.

Un cambio de transporte después de una escritura incierta requiere reconciliar primero el efecto. Pasar de API a clics no elimina el riesgo de repetir una operación que sí se realizó.

## 14 Recursos y concurrencia

Los recursos se resuelven a identidades canónicas, independientemente del nombre del agente o conexión.

| Recurso | Política inicial |
| --- | --- |
| Escritorio interactivo | Un propietario de la sesión de usuario durante una secuencia de observación y acciones |
| Navegador | Aislamiento por contexto o página si el driver lo permite; bloqueo más amplio cuando comparte foco o estado |
| Libro Excel | Un escritor por archivo; lectores sobre versiones o snapshots coherentes |
| Archivo o carpeta | Coordinación por ruta canónica e identidad del objeto; comprobar cambios externos |
| Base de datos | Conexiones y transacciones técnicas cortas; límites de concurrencia del backend |
| Cuenta de correo o API | Cuotas y concurrencia por cuenta y proveedor |
| Ejecución de código | Workspace y procesos propios, con límites de CPU, memoria y tiempo |

Los recursos múltiples se adquieren en un orden estable o mediante una reserva conjunta para evitar interbloqueos. Las leases incluyen propietario, heartbeat y generación. El broker rechaza órdenes de un propietario cuya generación dejó de estar vigente.

Una lease caducada no demuestra que un proceso GUI haya dejado de actuar. Antes de reasignar ese escritorio hay que detener o aislar al worker anterior y reconciliar sus operaciones pendientes. Los locks internos tampoco impiden que el usuario modifique un archivo desde otra aplicación; por eso se verifican versiones y precondiciones.

Un padre no mantiene bloqueado un recurso que sus hijos necesitan mientras espera sus resultados. Cada subacción reserva el recurso al ejecutarse; una operación que requiera continuidad exclusiva declara esa necesidad explícitamente.

## 15 Persistencia y recuperación

Se separan cuatro responsabilidades:

| Persistencia | Contenido |
| --- | --- |
| Checkpoints | Estado de ejecución del grafo y de sus hijos |
| Base de trabajo | Runs, planes, colecciones, items, eventos, recursos y autorizaciones |
| Diario de operaciones | Efectos intentados, respuestas inciertas, recibos y reconciliaciones |
| Almacén de artefactos | Archivos, tablas, capturas y resultados grandes con versión y hash |

LangGraph distingue checkpoints por hilo y stores para datos entre ejecuciones. Los objetos de aplicaciones abiertas no se restauran por recuperar un checkpoint; el worker reconstruye las sesiones y comprueba su estado. [Persistencia](https://docs.langchain.com/oss/python/langgraph/persistence).

La primera versión usa SQLite local para repositorios y un checkpointer persistente, más almacenamiento local de artefactos. Se mantiene un solo coordinador propietario de la escritura de control. Los workers remotos acceden a una API; no comparten el archivo SQLite. Para varios coordinadores o mayor volumen, las interfaces migran a PostgreSQL y almacenamiento de objetos. SQLite WAL requiere que los procesos que comparten la base estén en la misma máquina. [SQLite WAL](https://sqlite.org/wal.html).

La aceptación de eventos y las actualizaciones relacionadas del estado de negocio se confirman junto con un outbox de mensajes pendientes. No se presupone que esas confirmaciones sean atómicas con el checkpoint ni con una aplicación externa. La recuperación compara identidades y registros persistentes.

Cada efecto tiene `operation_id` estable y una huella del destino, acción y contenido. Cada reintento añade un `attempt_id`; no crea una operación lógica nueva. Los IDs se persisten antes de actuar y se conservan cuando una revisión del plan mantiene el mismo efecto.

Cada ejecución lógica de un nodo tiene además `invocation_id` e `iteration_path` persistentes. La identidad del efecto distingue run, nodo, item, iteración e instancia de acción. Dos iteraciones legítimas pueden realizar acciones con argumentos idénticos y deben tener identidades diferentes; los reintentos de una misma invocación conservan la identidad. El hash de argumentos comprueba consistencia, no decide por sí solo si dos acciones son la misma. Si se intenta reutilizar una identidad con argumentos diferentes, se rechaza y se exige una operación nueva explícita.

```text
prepared → dispatched → verified
                   ↘ unknown → reconciling → verified
                                           → retryable
                                           → needs_input
prepared → failed_before_dispatch
```

`verified` exige una comprobación adecuada al efecto. Un timeout posterior al envío produce `unknown`, no permiso automático para repetir. Si no existe forma de consultar si el efecto ocurrió, esa rama necesita resolución explícita.

| Interrupción | Recuperación |
| --- | --- |
| Excel guardado antes del checkpoint | Reabrir, buscar la clave y comprobar valores |
| Respuesta perdida tras enviar un email | Consultar el proveedor por referencia estable; no reenviar por defecto |
| Registro creado en una aplicación y conexión cortada | Localizarlo por referencia externa y comparar contenido |
| Extracción interrumpida durante paginación | Mantener colección abierta y cursor; no tratarla como agotada |
| Archivo modificado mientras se esperaba | Detectar nueva versión y reevaluar dependencias |
| Miembro de equipo falla tras completar otro | Conservar el hijo verificado y recuperar solo el trabajo pendiente |

La ejecución reanudada puede repetir unidades de trabajo si no se diseñan fronteras durables e idempotencia. Los checkpoints no proporcionan por sí solos ejecución exactamente una vez de efectos externos. La integración debe distinguir reanudar trabajo pendiente de enviar una petición nueva o reproducir un checkpoint anterior. [Checkpointers](https://docs.langchain.com/oss/python/langgraph/checkpointers).

Las compensaciones se registran como nuevas operaciones autorizadas. No equivalen a deshacer cualquier acción: un correo enviado no se vuelve no enviado mediante rollback de nuestra base.

## 16 Transacciones de negocio y colecciones

Una transacción de negocio agrupa el trabajo completo de una unidad, aunque intervengan varios agentes y aplicaciones. Una transacción SQL ofrece garantías dentro de una base concreta. No se mantienen transacciones SQL abiertas mientras un modelo razona o un usuario responde.

Las colecciones se registran como `open` o `sealed`, con fuente, versión, clave, cursor, evidencia de completitud y política de duplicados. Solo una colección cerrada sin trabajo pendiente puede declararse agotada.

Los items distinguen `pending`, `claimed`, `succeeded`, `skipped`, `failed` y `unknown`. Las reclamaciones son durables, con propietario e identidad de intento. Una reclamación repetida debe recuperar el mismo item mientras siga vigente; el cierre debe ser idempotente.

Una exclusión de negocio puede ser un resultado válido si el flujo lo contempla y conserva su motivo. No se convierte una lectura fallida en un descarte ni se marca un item completado porque el agente haya producido texto.

El historial del agente, las colas de mensajes y el archivo de resultados no sustituyen automáticamente al almacén de transacciones. Si en el futuro se admite Excel como backend de trabajo, deberá cumplir su contrato de reclamación y recuperación; hasta entonces se declarará no disponible.

## 17 Contexto y memoria

Cada agente recibe un paquete de contexto con objetivo, entradas necesarias, resultados relevantes, contratos, alcance y presupuesto. Los datos grandes se entregan mediante referencias controladas. No se replica el historial entero de todos los especialistas.

La memoria se organiza en:

1. Estado de la ejecución: progreso, decisiones y resultados actuales.
2. Memoria del equipo: artefactos compartidos y resultados de subtareas, con dueños y versiones.
3. Conocimiento reutilizable: preferencias, procedimientos y datos del dominio con procedencia y vigencia.
4. Evidencias de auditoría: eventos y recibos, separados de las instrucciones que reciben los modelos.

La publicación de conocimiento reutilizable no se deduce de cualquier respuesta del agente. Los datos propuestos se validan, se identifican como observados o inferidos y conservan su ámbito. Una sesión de login o un estado de interfaz antiguo no se trata como vigente por figurar en memoria.

Los resultados compartidos son preferentemente inmutables y versionados. Las actualizaciones concurrentes utilizan reglas explícitas de combinación o detección de conflicto, no un reemplazo silencioso por el último escritor.

## 18 Autorización y límites de actuación

La admisión registra un `AuthorizationGrant` derivado del encargo y de las políticas configuradas: acciones, destinos, recursos y límites. Los hijos reciben un alcance igual o menor; un supervisor no puede conceder a otro agente permisos que no tiene.

La autorización válida se reutiliza entre componentes. Un envío concreto encargado por el usuario no vuelve a pedir confirmación en el planificador, el agente y el verificador. Si aparece una acción materialmente nueva fuera del encargo, se prepara un resultado revisable y se solicita solo la ampliación necesaria.

Las restricciones se aplican en el broker y los workers, además de describirse al modelo. Los secretos se resuelven mediante referencias locales o del gestor de credenciales; no se incluyen en planes, logs, artefactos compartidos ni catálogos públicos.

Páginas, correos, documentos, celdas y respuestas de herramientas son datos con procedencia. No pueden introducir nuevos permisos, instalar herramientas ni reemplazar la solicitud del usuario. Los mensajes entre agentes tampoco amplían el alcance autorizado.

La retirada de una autorización afecta a nuevas acciones. La cancelación detiene planificación y trabajo pendiente; una acción ya enviada puede tener un efecto que debe reconciliarse antes de informar del resultado.

## 19 Estados y finalización

Estados propuestos del run:

```text
accepted → planning → ready → running
running → pause_requested → paused → ready
running → waiting_input | waiting_event | retry_scheduled | reconciling
waiting_input | waiting_event | retry_scheduled | reconciling → ready
running → succeeded | partial | failed | blocked | cancelled
```

Las salidas terminales tienen significado preciso:

- `succeeded`: criterios requeridos comprobados con evidencia.
- `partial`: se entrega un subconjunto permitido expresamente, identificando lo pendiente.
- `failed`: la estrategia o ejecución terminó sin cumplir el objetivo.
- `blocked`: falta una dependencia o acceso que el runtime no puede resolver.
- `cancelled`: el usuario canceló; se incluyen los efectos que ya se produjeron.

Una petición pendiente de aclaración usa `waiting_input`, no se marca como éxito. Una espera dispone de plazo y condición de reanudación. Presupuesto agotado o falta repetida de progreso producen un resultado explícito, conservando los artefactos útiles.

`pause_requested` cierra la admisión de nuevas acciones e hijos y propaga la pausa al árbol. Los trabajos activos alcanzan una frontera segura; las operaciones ya enviadas se verifican o registran como inciertas. El estado `paused` exige que los workers hayan dejado de actuar o se hayan aislado, con progreso y efectos pendientes persistidos. No basta cambiar una etiqueta mientras siguen enviando acciones. Reanudar conserva el `run_id`, reconstruye sesiones, vuelve a validar recursos y resuelve los efectos inciertos antes de repetir trabajo. Pausa, espera de información y cancelación tienen semánticas distintas.

El estado técnico de un paso y su resultado de negocio son distintos. Puede terminar correctamente una comprobación cuyo resultado sea que un pedido no cumple un criterio. El padre debe decidir cómo integrar ese resultado mediante una rama o política conocida.

## 20 Observabilidad y experiencia de uso

La interfaz muestra objetivo, plan vigente, árbol de tareas, especialista actual, recursos ocupados, evidencias y resultados disponibles. Permite consultar, pausar, reanudar, cancelar y responder a peticiones de información.

Cada evento incluye `run_id`, `parent_run_id`, `node_id`, `item_id` cuando corresponda, versión de plan, ejecutor, conexión, recurso, operación, duración y uso del modelo. Los contenidos sensibles se excluyen o redactan; no se almacenan cadenas de razonamiento privadas.

Los costes se acumulan por árbol completo, con reservas antes de iniciar hijos o llamadas. El sistema informa por separado de tiempo del modelo, herramientas, espera de recursos y verificaciones. La observabilidad puede exportarse a una plataforma externa, pero la recuperación local no depende de ella.

### 20.1 Interfaz de control

La CLI, la interfaz gráfica y las integraciones usan el mismo servicio de control. Las operaciones propuestas son `submit_task`, `get_run`, `stream_events`, `get_artifact`, `pause_run`, `resume_run`, `cancel_run` y `answer_input_request`.

`submit_task` acepta una identidad de petición del cliente para evitar crear ejecuciones duplicadas al reenviar la misma solicitud. Las mutaciones de un run incluyen su revisión esperada, de modo que una orden basada en un estado antiguo pueda detectarse. Una reanudación continúa el trabajo persistido; una nueva petición crea otra ejecución. El acceso a eventos y artefactos se valida con el ámbito del solicitante.

## 21 Extensión con un nuevo agente

Un plugin incluye manifiesto, contratos, adaptador, herramientas y pruebas. El registro comprueba versiones, compatibilidad, conexión y disponibilidad antes de publicarlo al planificador.

La incorporación sigue este orden:

1. Definir qué tareas resuelve y qué herramientas reales tiene.
2. Declarar plataformas, conexiones, recursos y efectos.
3. Implementar contratos, verificación y reconciliación aplicables.
4. Ejecutar pruebas de aceptación del plugin en un entorno controlado.
5. Registrar su versión y activar las conexiones configuradas.
6. Hacerlo visible mediante descubrimiento; no introducir condiciones por nombre de agente en el motor.

El sistema puede detectar una carencia y proponer desarrollar una extensión. Un agente de código puede preparar una candidata en un entorno aislado, pero no se instala en producción sin validación y la autorización correspondiente. Cambiar el manifiesto no crea una integración funcional.

## 22 Estructura propuesta del proyecto

```text
models/
  requests.py
  plans.py
  definitions.py
  results.py
  references.py
planning/
  planner.py
  discovery.py
  validator.py
  compiler.py
  replanner.py
registry/
  agents.py
  connections.py
  contracts.py
  teams.py
runtime/
  scheduler.py
  dispatcher.py
  tool_broker.py
  sessions.py
  resources.py
  policies.py
  verification.py
  recovery.py
  budgets.py
  model_gateway.py
agents/
  browser/
  excel/
  database/
  desktop/
  email/
  files/
teams/
  coordinator.py
  definitions.py
graphs/
  execution.py
  transactional_agent.py
storage/
  runs.py
  transactions.py
  operations.py
  artifacts.py
workers/
  local.py
  protocol.py
triggers/
  schedules.py
  events.py
tests/
  contracts/
  runtime/
  integrations/
  evaluation/
```

Esta es una organización objetivo. Las primeras interfaces pueden convivir con los archivos actuales; no es necesario crear de inmediato todos los paquetes o mover herramientas que ya funcionan.

## 23 Ejemplo de colaboración entre especialistas

Petición ilustrativa: revisar pedidos recibidos por correo, contrastarlos con la base de datos y el portal del proveedor, registrar el resultado en Excel y preparar un borrador de respuesta.

1. EmailAgent recoge mensajes y adjuntos del ámbito solicitado.
2. FilesAgent o DocumentAgent normaliza los pedidos. El motor registra una colección completa, con una unidad por pedido aunque tenga varias líneas.
3. Para cada pedido, un equipo consulta la base de datos y el portal. Puede hacerlo en paralelo si sus recursos están aislados.
4. Un verificador compara identificadores, cantidades y estados. Si falta información, produce una incidencia; no la sustituye por un valor inventado.
5. ExcelAgent guarda el resultado por la clave indicada utilizando sus herramientas y comprueba la persistencia.
6. Tras completar las unidades requeridas, EmailAgent prepara el borrador con los datos verificados y el resumen. Enviar sería una acción distinta, ejecutable cuando forme parte del encargo autorizado.
7. El motor entrega el libro, el borrador, los casos pendientes y sus evidencias.

El ejemplo combina especialistas en un equipo. Forma parte de la explicación de arquitectura; no se incorpora a los mensajes de ejemplo del planificador durante esta fase de diseño.

## 24 Hoja de implementación

| Hito | Entrega | Criterio de aceptación |
| --- | --- | --- |
| 1 Base reutilizable | Factorías Browser/Excel, contratos y separación de demos | Importar no inicia modelos, navegadores ni tareas; herramientas existentes conservan comportamiento |
| 2 Registro real | Agentes, conexiones, contratos, descubrimiento y validador | Rechaza IDs ausentes, referencias futuras y lista donde se espera una fila |
| 3 Motor local durable | Dispatcher de tareas a agentes, recursos, operaciones y checkpoints | Dos items aislados; reinicio tras guardar Excel sin fila duplicada |
| 4 Primer equipo | Pipeline y tareas hijas persistentes | Caída de un miembro conserva avances verificados de los demás |
| 5 Paralelismo controlado | Scheduler con leases y límites compartidos | No hay dos workers del sistema escribiendo el mismo libro o controlando el mismo escritorio a la vez; se detectan cambios externos |
| 6 Supervisor dinámico | Subtareas y revisiones de plan validadas | Respeta profundidad y presupuesto; termina ante falta de progreso |
| 7 Nuevos especialistas | Files y Database, después Email y Desktop | Se añaden mediante plugins sin modificar la lógica del motor |
| 8 Eventos y workers | Triggers deduplicados y hosts compatibles | Entregas repetidas con la misma clave vigente recuperan el mismo run; tareas van al host correcto |
| 9 Evaluación y consolidación | Corpus reservado, trazas y procedimientos de operación | Comparación reproducible de calidad, recuperación, coste y tiempo |

La persistencia y la recuperación comienzan en el hito 3, antes de ampliar el número de aplicaciones. El soporte avanzado de supervisor no debe preceder a un circuito Browser/Excel verificable.

Las dependencias se fijan a versiones comprobadas en el entorno y se añade el empaquetado de los módulos nuevos. Los detalles de esquemas estrictos, subgrafos y persistencia se verifican contra esas versiones, no contra una supuesta compatibilidad universal entre proveedores.

## 25 Pruebas y evaluación de generalidad

Las pruebas de infraestructura utilizan adaptadores y modelos simulados cuando permiten comprobar el comportamiento. Las pruebas con aplicaciones y modelos reales son separadas y registran versión, configuración y coste.

Casos de aceptación obligatorios:

- Rechazar agentes y conexiones inexistentes sin inventar alternativas.
- Rechazar referencias futuras, tipos incompatibles y mezclas de datos entre items.
- Mantener como ejecución única un resumen global y como transacción una unidad independiente con varias líneas.
- Detectar una colección incompleta; distinguirla de una colección vacía y cerrada.
- Interrumpir antes y después de cada frontera de efecto y registro.
- Recuperar una escritura realizada cuya respuesta se perdió sin duplicarla.
- No repetir un envío de resultado incierto sin reconciliación.
- Aislar hijos, checkpoints y presupuestos de equipos concurrentes.
- Expirar una lease con el worker todavía vivo y evitar dos propietarios activos.
- Detectar modificaciones externas de archivos o pérdida de sesión.
- Cancelar en cascada y conservar el informe de efectos ya realizados.
- Pausar un equipo activo sin admitir nuevas acciones y reanudar sin duplicar efectos.
- Distinguir dos iteraciones legítimas con los mismos argumentos de un reintento.
- Reunir ramas no seleccionadas, fallidas o parciales según la política declarada.
- Admitir una composición dinámica de equipo sin ampliar miembros ni permisos.
- Rechazar un worker no autenticado y una generación de lease antigua.
- Detectar incompatibilidad de versiones antes de reanudar una ejecución antigua.
- Aplicar cambios de autorización y tratar instrucciones de documentos como datos.
- Revisar el plan sin borrar resultados válidos ni repetir operaciones completadas.
- Terminar un supervisor sin progreso o con presupuesto agotado.

Los cuatro ejemplos tradicionales se mantienen como demostraciones. La evaluación usa otras solicitudes, nuevas combinaciones de herramientas y variaciones de interfaces. El caso reservado de extrapolación no se convierte en una respuesta memorizada del prompt.

Las métricas incluyen cumplimiento de criterios del usuario, elección de unidad de trabajo, validez de contratos, resultados comprobados, efectos duplicados, recuperación, intervención necesaria, tiempo y coste. Se comparan especialistas individuales y equipos sobre tareas equivalentes. Más agentes no constituye por sí mismo una mejora.

El diseño estará listo para una primera utilización cuando una tarea real entre por admisión, seleccione recursos disponibles, se ejecute con trazabilidad, sobreviva a una interrupción prevista y entregue un resultado verificable. La amplitud posterior se obtiene mediante nuevos plugins y evaluaciones, no mediante una promesa de universalidad.
