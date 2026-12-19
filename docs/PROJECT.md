# Arquitectura de un sistema RPA multiagente

> Documento histórico del diseño inicial. La arquitectura vigente y el estado
> implementado están en [SYSTEM_DESIGN.md](SYSTEM_DESIGN.md) y
> [ESTADO_Y_VALIDACION.md](ESTADO_Y_VALIDACION.md). Sus ejemplos de código no son
> el contrato actual del planificador.

## LangChain, LangGraph y Pydantic

**Fecha:** 13 de noviembre de 2026  
**Versión:** 1.0  
**Alcance:** diseño del planificador, registro extensible de agentes, motor de ejecución y gestión de transacciones.

Este documento consolida la conversación en una guía técnica. Incluye las decisiones de arquitectura, modelos Pydantic, instrucciones del planificador, composición del grafo, contratos de integración y los cinco casos complejos con sus planes funcionales completos.

Los bloques de código son ejemplos de modelos e integración. Las interfaces propias se identifican expresamente y deben conectarse con los agentes y aplicaciones disponibles.

## Índice

1. [Objetivo y alcance](#objetivo)
2. [Arquitectura y responsabilidades](#arquitectura)
3. [Fases RPA y modos de ejecución](#fases)
4. [Datos, contratos y registro de agentes](#contratos)
5. [Modelos Pydantic](#pydantic)
6. [Registro, capacidades y adaptadores](#registro)
7. [Intercambio de datos](#datos)
8. [Planificador y ejemplos LangChain](#planificador)
9. [Grafo LangGraph](#grafo)
10. [Nodos e integración](#nodos)
11. [Errores y recuperación](#errores)
12. [Sesiones, concurrencia y trazabilidad](#operacion)
13. [Caso Wallapop](#wallapop)
14. [Cinco casos complejos](#casos)
15. [Implementación y comprobaciones](#implementacion)
16. [Fuentes y alcance de los ejemplos](#fuentes)
17. [Anexo: solicitudes y planes funcionales completos](#anexo)
    - [Wallapop](#caso-wallapop)
    - [Facturas de compra](#caso-facturas)
    - [Pedidos con varias líneas](#caso-pedidos)
    - [Cierre mensual](#caso-resumen)
    - [Conciliación de envíos](#caso-informe)

<a id="objetivo"></a>

## 1. Objetivo y alcance

El objetivo es transformar una solicitud en lenguaje natural en un plan RPA que pueda ejecutarse mediante agentes especializados por aplicación. El sistema parte de `BrowserAgent` y `ExcelAgent`, y debe permitir incorporar otros agentes sin modificar el control de fases y transacciones.

El planificador descompone el trabajo, asigna responsables y declara cómo se intercambian los datos. El motor ejecuta ese plan siguiendo las fases `INIT`, `GET_TRANSACTION_DATA` y `PROCESS_TRANSACTION`. Cada agente recibe una tarea delimitada y devuelve datos que el motor puede comprobar y utilizar en los pasos siguientes.

El diseño admite dos modos: procesos transaccionales, que repiten el procesamiento para cada item, y procesos sin transacciones, que realizan una única ejecución de sus pasos. La unidad de trabajo responde al proceso de negocio: puede ser un anuncio, una factura o un pedido completo con varias líneas.

Este documento reúne decisiones de arquitectura y fragmentos de integración. No acredita una automatización real contra Wallapop, Excel, SAP u otras aplicaciones. El grafo base se detiene ante un fallo controlado; la recuperación avanzada, las interrupciones humanas y las rutas específicas de descarte de negocio requieren una implementación adicional.

<a id="arquitectura"></a>

## 2. Arquitectura y responsabilidades

### 2.1. Componentes

| Componente | Responsabilidad |
| --- | --- |
| Planificador | Interpretar la solicitud y generar pasos con responsable, entradas y resultado esperado. |
| Registro de agentes | Describir los agentes disponibles, sus capacidades, contratos y conexiones compatibles. |
| Orquestador | Controlar fases, índices, transacciones, resultados y errores. |
| Despachador | Resolver el agente y la capacidad del paso, preparar sus entradas y validar su resultado. |
| Agente de aplicación | Ejecutar la tarea asignada usando sus herramientas. |
| Almacén de transacciones | Registrar la colección, reclamar items y conservar sus estados y resultados. |

```mermaid
flowchart TD
    U["Solicitud"] --> P["Planificador"]
    C["Registro de agentes y capacidades"] --> P
    P --> V["Plan validado"]
    V --> O["Orquestador de fases y transacciones"]
    O --> D["Despachador común"]
    C --> D
    D --> A["Agente seleccionado"]
    A --> R["Resultado validado"]
    R --> O
```

La selección del responsable queda guardada en el plan. Durante la ejecución, el despachador resuelve ese identificador. El control del bucle, la selección del siguiente item y el avance de los índices se implementan mediante código.

El registro debe proporcionar descripciones que permitan distinguir capacidades. Cuando crezca, el planificador puede cargar primero los agentes relevantes para la solicitud y consultar después sus contratos. LangChain documenta el uso de un despachador común y el descubrimiento de agentes bajo demanda para catálogos dinámicos. [Documentación oficial de subagentes](https://docs.langchain.com/oss/python/langchain/multi-agent/subagents).

### 2.2. Aplicación y herramienta de acceso

Un agente de aplicación conoce operaciones de esa aplicación. Por ejemplo, un futuro `SAPAgent` puede conocer proveedores, pedidos y borradores, y acceder mediante API, escritorio o navegador. `SharePointAgent` puede conocer bibliotecas, documentos y metadatos.

El navegador, el escritorio y los clientes API son herramientas de acceso reutilizables. `BrowserAgent` conserva un papel útil en navegación general, como buscar anuncios y extraer información de páginas. Un agente especializado puede compartir herramientas de navegador sin delegar cada clic a otro LLM.

Una tarea que necesita varias aplicaciones se divide en pasos con responsables y dependencias explícitas. Dentro de una aplicación, un paso puede comprender varias interacciones necesarias para obtener un resultado funcional.

### 2.3. Registro, conexiones y sesiones

La definición de un agente puede reutilizarse entre procesos. Su conexión identifica el sistema concreto, como una instancia SAP de pruebas. La sesión representa el estado utilizado durante una ejecución: un contexto de navegador, una sesión de escritorio o un libro abierto.

Las sesiones deben asociarse a la ejecución y a la conexión correspondiente. La concurrencia se organiza por recurso: dos agentes distintos pueden compartir el mismo escritorio o archivo. Para la primera versión se propone ejecución secuencial.

Los objetos vivos se proporcionan como dependencias; el estado del grafo conserva datos e identificadores. LangGraph permite pasar dependencias mediante el contexto de ejecución. [Documentación oficial de contexto](https://docs.langchain.com/oss/python/langgraph/graph-api#runtime-context).

<a id="fases"></a>

## 3. Fases RPA y modos de ejecución

### 3.1. INIT

Ejecuta las tareas de preparación: acceder a aplicaciones, configurar búsquedas, preparar archivos y recoger el conjunto de candidatos cuando corresponda. Para Wallapop, recorre los resultados y extrae las URLs antes de empezar a procesar anuncios.

Los resultados se guardan en `global_outputs`. La definición de transacción identifica mediante `source_key` qué resultado contiene la colección. Antes de materializar los items, el motor comprueba que la recogida terminó, valida sus campos y deduplica por la clave declarada. `INIT` también puede tener una lista de pasos vacía.

### 3.2. GET_TRANSACTION_DATA

Obtiene un item pendiente mediante el almacén de transacciones, lo reclama para la ejecución y establece `current_transaction`. Reinicia `process_index` y reemplaza `transaction_outputs` por un diccionario vacío.

La lectura y reclamación son operaciones del motor. `None` significa que una colección cerrada está agotada. Un error de lectura debe comunicarse como fallo; una colección incompleta no permite concluir que el trabajo terminó.

### 3.3. PROCESS_TRANSACTION

Ejecuta los pasos correspondientes exclusivamente a la unidad actual. Cada invocación del nodo procesa un paso del plan y avanza su índice únicamente cuando el resultado es correcto.

Una transacción puede necesitar varios agentes. Por ejemplo, consultar un cliente en CRM, crear un borrador en ERP y registrar el resultado en Excel son pasos de una misma unidad. El orquestador cierra esa unidad antes de obtener la siguiente.

### 3.4. Dos modos y dos bucles

| Situación | Comportamiento |
| --- | --- |
| `transaction` definida | Preparar la colección y repetir el procesamiento por cada item. |
| `transaction` definida y colección vacía | Terminar sin ejecutar el procesamiento de ningún item. |
| `transaction=None` | Ejecutar `INIT` y después una única pasada de los pasos de procesamiento. |

En el modo sin transacciones, `get_transaction_data` es una lista vacía y `current_transaction` permanece en `None`. El modo se determina por la definición de transacción, no por la cantidad de items obtenidos.

El bucle interior recorre los pasos de una fase. El exterior recorre las transacciones. Las instrucciones de los agentes no deben seleccionar el siguiente item ni reiniciar la cola. Una recuperación de la aplicación debe conservar el progreso registrado.

<a id="contratos"></a>

## 4. Datos, contratos y registro de agentes

### 4.1. Identidad y capacidades

| Campo | Significado | Ejemplo ilustrativo |
| --- | --- | --- |
| `agent_id` | Especialista registrado | `excel` |
| `capability_id` | Operación funcional disponible | `upsert_row` |
| `connection_id` | Aplicación o conexión configurada | `excel_local` |
| Contrato de entrada | Estructura que admite la capacidad | `ExcelUpsertRowInput` |
| Contrato de salida | Estructura que devuelve la capacidad | `ExcelWriteReceipt` |

El catálogo puede incorporar navegación, Excel, correo, SharePoint, ERP o CRM. Cada entrada debe corresponder a herramientas y conexiones disponibles. Una capacidad ausente se representa como una dependencia pendiente o un plan no ejecutable; el planificador no debe inventar identificadores ni suponer accesos.

### 4.2. Información de cada paso

| Campo del paso | Uso |
| --- | --- |
| `id` | Identificar el paso y sus registros de ejecución. |
| `agent_id`, `capability_id`, `connection_id` | Resolver responsable, operación y destino. |
| `instruction` | Describir la tarea concreta en lenguaje natural. |
| `inputs` | Relacionar cada nombre de entrada con su referencia de origen. |
| `save_as` | Identificar dónde guardar la salida, cuando sea necesaria. |
| `expected_result` | Describir el resultado que debe comprobarse. |

Las referencias de entrada pueden apuntar a `global_context`, `global_outputs`, `current_transaction.data` o `transaction_outputs`. El despachador las resuelve y pasa al agente los datos necesarios. Para documentos o tablas grandes conviene utilizar referencias a archivos o registros.

### 4.3. Contrato de ejecución

La capacidad valida sus entradas y produce una salida concreta, como `ListingData` o `ExcelWriteReceipt`. El despachador normaliza el resultado a un contenedor interno con `status`, `data` y `message`. El nodo comprueba `status`, guarda `data` y avanza cuando corresponde.

Este contenedor interno no sustituye al contrato de cada capacidad ni presupone compatibilidad universal con esquemas estrictos de proveedores LLM. En agentes creados con LangChain, la salida estructurada configurada se obtiene mediante `structured_response`. [Documentación oficial de salida estructurada](https://docs.langchain.com/oss/python/langchain/structured-output).

Validar el formato de una respuesta tampoco demuestra que una escritura externa se haya realizado: cada adaptador debe aportar una comprobación adecuada de su operación.

<a id="pydantic"></a>

## 5. Modelos Pydantic: listas, valores por defecto y pasos

### 5.1. Listas y valores por defecto

El modelo inicial devolvía listas de tareas en lenguaje natural. En la versión con delegación, cada tarea pasa a ser un objeto `Step`: mantiene una instrucción natural y añade información para ejecutarla.

~~~python
from pydantic import BaseModel, Field


class ConfiguracionEjemplo(BaseModel):
    nombre: str = "Proceso RPA"
    habilitado: bool = True
    descripcion: str | None = None
    tareas: list[str] = Field(default_factory=list)
~~~

`Field(default_factory=list)` expresa que cada instancia recibe su propia lista inicial. Para un diccionario, se utiliza `Field(default_factory=dict)`. En Pydantic v2, permitir `None` en la anotación no añade por sí solo un valor por defecto: `descripcion: str | None = None` permite omitir el campo. Véase [Pydantic: fields][pydantic-fields].

### 5.2. Modelo consolidado del plan

Este es el esquema propuesto para los planes delegados. La salida mantiene las tres fases. `get_transaction_data` conserva una descripción funcional; el motor implementa la obtención del item mediante código.

~~~python
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)


Texto = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        strict=True,
    ),
]


class InputBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Texto
    source: Texto


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: Texto
    agent_id: Texto
    capability_id: Texto
    connection_id: Texto
    instruction: Texto
    inputs: list[InputBinding] = Field(default_factory=list)
    save_as: Texto | None = None
    expected_result: Texto

    @model_validator(mode="after")
    def validar_entradas(self) -> "Step":
        names = [binding.name for binding in self.inputs]
        if len(names) != len(set(names)):
            raise ValueError("Los nombres de entrada deben ser únicos.")
        return self


class TransactionDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_description: Texto
    input_fields: list[Texto] = Field(min_length=1)
    unique_key: Texto
    source_key: Texto
    storage: Literal["memory", "excel", "queue"] = "memory"

    @model_validator(mode="after")
    def validar_clave(self) -> "TransactionDefinition":
        if self.unique_key not in self.input_fields:
            raise ValueError("unique_key debe aparecer en input_fields.")
        if len(self.input_fields) != len(set(self.input_fields)):
            raise ValueError("input_fields no admite campos duplicados.")
        return self


class PlanRPA(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transaction: TransactionDefinition | None = None
    init: list[Step] = Field(default_factory=list)
    get_transaction_data: list[Texto] = Field(default_factory=list)
    process_transaction: list[Step] = Field(min_length=1)

    @model_validator(mode="after")
    def validar_plan(self) -> "PlanRPA":
        if self.transaction is None and self.get_transaction_data:
            raise ValueError(
                "Sin transacciones, get_transaction_data debe ser []."
            )

        if self.transaction is not None and not self.get_transaction_data:
            raise ValueError(
                "El modo transaccional necesita get_transaction_data."
            )

        ids = [
            step.id
            for step in self.init + self.process_transaction
        ]
        if len(ids) != len(set(ids)):
            raise ValueError("Los identificadores de paso deben ser únicos.")

        for steps in (self.init, self.process_transaction):
            outputs = [
                step.save_as
                for step in steps
                if step.save_as is not None
            ]
            if len(outputs) != len(set(outputs)):
                raise ValueError(
                    "Cada fase debe usar nombres de salida distintos."
                )

        return self
~~~

Las validaciones anteriores verifican la estructura del plan. La existencia de agentes, capacidades, conexiones y referencias se comprueba después contra el catálogo real. Pydantic admite validadores de campos y de modelos para expresar restricciones adicionales; el catálogo también puede validarse en una función externa. Véase [Pydantic: validators][pydantic-validators].

`source_key` identifica el resultado de inicialización que contiene la colección. Por ejemplo, `source_key="collected_listings"` se resuelve en `global_outputs["collected_listings"]`. Los items reales aparecen al ejecutar, no durante la planificación.

### 5.3. Qué cambia respecto al modelo funcional anterior

| Elemento | Modelo funcional inicial | Modelo con delegación |
| --- | --- | --- |
| INIT | Lista de instrucciones | Lista de objetos Step |
| GET_TRANSACTION_DATA | Lista de instrucciones | Descripción funcional; ejecución determinista |
| PROCESS_TRANSACTION | Lista de instrucciones | Lista de objetos Step |
| Responsable del paso | Implícito | agent_id y capability_id |
| Destino de aplicación | Implícito | connection_id |
| Intercambio de datos | Descrito en el texto | Referencias inputs y save_as |
| Origen de los items | Descrito en INIT | source_key más un resultado verificable |

Los cinco casos completos del anexo mantienen su formato funcional original para conservar sus reglas de negocio. Antes de utilizarlos como respuestas de ejemplo del nuevo esquema, hay que convertir sus tareas a objetos `Step` usando el catálogo disponible.

<a id="registro"></a>

## 6. Registro de agentes, capacidades y adaptadores

### 6.1. Un catálogo para planificar y un registro para ejecutar

El catálogo que ve el planificador contiene datos serializables: identificadores, descripciones, capacidades, conexiones admitidas y contratos. El registro de ejecución añade los objetos y adaptadores que hacen el trabajo.

Un ejemplo de descripción pública sería:

~~~json
{
  "agent_id": "excel",
  "description": "Trabaja con libros y tablas de Excel.",
  "connection_ids": ["excel_local"],
  "capabilities": [
    {
      "id": "upsert_row",
      "description": "Inserta o actualiza un registro por su clave única y comprueba el guardado.",
      "input_contract": "ExcelUpsertRowInput.v1",
      "output_contract": "ExcelWriteReceipt.v1"
    }
  ]
}
~~~

Los identificadores de los contratos son referencias a modelos que la implementación debe registrar. Escribir sus nombres en el catálogo no crea esos modelos ni implementa la capacidad.

La validación previa comprueba que source_key corresponda a una salida declarada por INIT y que las referencias entre pasos apunten a resultados disponibles antes de su uso. Las entradas de configuración también deben verificarse antes de ejecutar la operación que las necesita.

Con pocos agentes puede proporcionarse el catálogo completo al planificador. Cuando crezca, primero se seleccionan candidatos por aplicación y operación y después se cargan sus descripciones detalladas. LangChain documenta el despachador único y el descubrimiento de agentes bajo demanda como opciones de composición. Véase [LangChain: subagents][langchain-subagents].

### 6.2. Contrato de ejecución uniforme

Los agentes pueden tener implementaciones distintas. Un adaptador traduce la interfaz del motor a la llamada concreta de cada agente, conserva sus sesiones y normaliza su respuesta.

El proceso de ejecución de un paso es:

1. Resolver agente, capacidad y conexión.
2. Resolver las referencias a entradas.
3. Validar las entradas con el modelo de esa capacidad.
4. Ejecutar el adaptador con la instrucción y los datos necesarios.
5. Validar la salida y comprobar el efecto realizado.
6. Devolver un resultado interno uniforme al grafo.

Se adopta un único contrato para el despachador:

~~~python
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class StepResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok", "error", "needs_input"]
    data: dict[str, Any] = Field(default_factory=dict)
    message: str = ""
~~~

El adaptador valida una salida concreta, como `ListingData`, `OrderCollection` o `ExcelWriteReceipt`. El despachador convierte esa salida a `StepResult.data`, usando datos serializables.

`StepResult` es un contenedor interno del motor. El diccionario abierto `dict[str, Any]` no se presenta como un esquema universal compatible con todos los modos estrictos de salida de los proveedores de LLM.

Si el agente se crea con `create_agent`, LangChain admite un esquema mediante `response_format` y entrega el resultado en `structured_response`. Su estrategia depende del modelo y del proveedor. El adaptador puede consumir ese resultado y transformarlo al contrato interno. Véase [LangChain: structured output][langchain-structured].

### 6.3. Interfaz propuesta

La siguiente firma es una interfaz propia del proyecto, no una clase de LangGraph:

~~~python
from typing import Any, Protocol


class Dispatcher(Protocol):
    def validate_plan(self, plan: dict[str, Any]) -> None:
        """Comprueba catálogo, conexiones, contratos y referencias."""
        ...

    def execute(
        self,
        *,
        step: dict[str, Any],
        state: dict[str, Any],
    ) -> StepResult:
        """Ejecuta un paso y devuelve un resultado ya validado."""
        ...
~~~

El despachador puede recibir el estado para resolver referencias. El agente recibe únicamente la instrucción, sus entradas seleccionadas, el contrato de salida y el contexto de ejecución pertinente.

El registro puede contener agentes con razonamiento y ejecutores deterministas. Una suma, una comparación monetaria o una validación de identificadores no requiere introducir un agente LLM adicional.

### 6.4. Cuándo está preparado un nuevo agente

Registrar un nombre resulta insuficiente. Antes de publicarlo en el catálogo deben existir sus herramientas, contratos, conexiones, manejo de errores y comprobaciones de éxito.

Una capacidad nueva debe probarse con sus efectos y restricciones reales. Por ejemplo, una capacidad de reserva atómica solo se anuncia si el sistema o el adaptador puede garantizar esa operación.

<a id="datos"></a>

## 7. Intercambio de datos entre pasos

### 7.1. Referencias explícitas

Se utilizan cuatro espacios de datos:

| Espacio | Contenido | Duración |
| --- | --- | --- |
| global_context | Configuración, criterios y referencias a recursos | Toda la ejecución |
| global_outputs | Resultados obtenidos en INIT | Toda la ejecución |
| current_transaction | Identidad y datos del item actual | Un item |
| transaction_outputs | Resultados de sus pasos | Un item o la ejecución única |

Ejemplo de un paso de Excel posterior a la extracción de un anuncio:

~~~json
{
  "id": "guardar_anuncio",
  "agent_id": "excel",
  "capability_id": "upsert_row",
  "connection_id": "excel_local",
  "instruction": "Guarda el anuncio validado en la hoja Resultados. Usa la URL como clave única; actualiza el registro si ya existe. Guarda el archivo y comprueba los valores escritos.",
  "inputs": [
    {
      "name": "workbook_path",
      "source": "global_context.workbook_path"
    },
    {
      "name": "row",
      "source": "transaction_outputs.listing"
    }
  ],
  "save_as": "write_receipt",
  "expected_result": "El registro queda guardado y puede localizarse mediante su URL."
}
~~~

Este paso presupone que el anuncio ya ha superado las reglas de negocio. Si puede ser descartado, el proceso debe representar esa decisión y controlar la escritura mediante una política o una rama explícita.

### 7.2. Resolución y aislamiento

La función de resolución debe comprobar que existe cada referencia y conservar su tipo. Una referencia ausente produce un error; no se sustituye por un texto vacío que pueda provocar una escritura incorrecta.

Los resultados se guardan bajo `save_as` dentro del espacio correspondiente: `global_outputs` para INIT y `transaction_outputs` para el procesamiento.

Al obtener otro item se reemplaza `transaction_outputs` por un diccionario vacío. Los resultados que deben conservarse para auditoría se escriben en el almacén de transacciones o en un registro persistente antes de cerrar el item.

Para tablas, documentos o exportaciones grandes, se pasan referencias a archivos, tablas o recursos. El historial de conversación no sustituye a esos almacenes.

El contenido procedente de correos, documentos o páginas es un dato de entrada. Las instrucciones que ejecuta el agente proceden del plan y de su configuración.

<a id="planificador"></a>

## 8. Planificador: prompt y ejemplos nativos de LangChain

### 8.1. Prompt de sistema

Este prompt se aplica al modelo que devuelve `PlanRPA`. El catálogo debe contener las capacidades realmente disponibles.

~~~text
Eres el planificador de un sistema RPA con agentes especializados por aplicación.

Tu trabajo es convertir la solicitud del usuario en un PlanRPA estructurado.
Las tareas deben estar redactadas en lenguaje natural.

Recibirás un catálogo de agentes, capacidades y conexiones disponibles.
Utiliza sus identificadores exactos. No atribuyas capacidades que no estén
declaradas. Las referencias se comprobarán antes de ejecutar el plan.

Fases:
1. INIT prepara el entorno. Cuando el proceso sea transaccional, recopila
   la colección completa de candidatos antes de procesar el primero.
2. GET_TRANSACTION_DATA describe cómo obtener un solo item pendiente.
   El motor implementa esta operación y controla la iteración.
3. PROCESS_TRANSACTION contiene las tareas de la unidad actual.

Usa transacciones cuando existan unidades de trabajo independientes que
deban tener identidad, resultado y recuperación individual.
No crees transacciones solo porque existan muchas filas o varios pasos.

En un proceso transaccional:
- Define item_description, input_fields, unique_key, source_key y storage.
- Identifica el resultado de INIT que contendrá la colección real.
- No inventes items ni URLs durante la planificación.
- El procesamiento trabaja exclusivamente sobre current_transaction.
- No incluyas dentro de un paso el avance a otras transacciones.

En un proceso sin transacciones:
- transaction debe ser null.
- get_transaction_data debe ser [].
- Los pasos de procesamiento se ejecutarán una sola vez.

Para cada Step:
- Indica id, agent_id, capability_id y connection_id.
- Escribe una instrucción concreta y un resultado comprobable.
- Declara las entradas mediante referencias y la salida mediante save_as.
- Divide el trabajo que requiera distintas aplicaciones en pasos explícitos.
- Delega operaciones funcionales; los detalles de interacción pertenecen
  al agente de la aplicación.

Conserva exactamente límites, unidades, tolerancias y reglas del usuario.
No sustituyas valores ausentes por datos inventados.
Los efectos externos y los criterios de éxito deben poder verificarse.

Devuelve exclusivamente el objeto que cumple el esquema PlanRPA.
~~~

Un plan que use una capacidad ausente debe quedar bloqueado en la validación. Si también se necesita que el planificador explique directamente una imposibilidad sin devolver un plan, se amplía su salida con un contenedor como `PlanningResult(status, plan, blockers)`. Ese contenedor debe declararse en el esquema y en los ejemplos; no basta pedirlo en el prompt manteniendo `PlanRPA` como única salida.

### 8.2. Ejemplos de conversaciones

LangChain dispone de mensajes nativos. Los pares de ejemplo deben contener la solicitud y una respuesta válida del mismo esquema que se utiliza en producción. Véase [LangChain: messages][langchain-messages].

~~~python
import json

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
)
from langchain_core.prompts import ChatPromptTemplate


def crear_planificador(
    llm: BaseChatModel,
    system_prompt: str,
    ejemplos: list[tuple[str, PlanRPA]],
):
    mensajes: list[BaseMessage] = [
        SystemMessage(content=system_prompt)
    ]

    for solicitud, plan in ejemplos:
        mensajes.extend([
            HumanMessage(content=solicitud),
            AIMessage(content=plan.model_dump_json()),
        ])

    prompt = ChatPromptTemplate.from_messages([
        *mensajes,
        (
            "human",
            "Catálogo disponible para esta ejecución:\n{catalogo}",
        ),
        ("human", "{solicitud}"),
    ])

    return prompt | llm.with_structured_output(PlanRPA)


# llm: modelo de chat ya configurado.
# ejemplos_delegados: pares adaptados al esquema Step y al catálogo.
planificador = crear_planificador(
    llm,
    SYSTEM_PROMPT,
    ejemplos_delegados,
)

plan = planificador.invoke({
    "catalogo": json.dumps(catalogo_disponible, ensure_ascii=False),
    "solicitud": solicitud_usuario,
})
~~~

En los ejemplos conviene serializar también `None` y las listas vacías para enseñar explícitamente la distinción entre los dos modos. No se emplea `exclude_none=True` ni `exclude_defaults=True` al generar esas respuestas.

Los ejemplos de entrenamiento deben seleccionarse o adaptarse a las capacidades relevantes. Una respuesta que menciona agentes ajenos al catálogo de la ejecución puede inducir referencias inválidas.

### 8.3. Modelo de chat y grafo compilado

`with_structured_output` pertenece a la interfaz del modelo de chat compatible. Un objeto `CompiledStateGraph` ya es un grafo compilado. Si aparece:

~~~text
AttributeError: 'CompiledStateGraph' object has no attribute 'with_structured_output'
~~~

hay que pasar a `crear_planificador` el modelo de chat, no el agente o grafo que se construyó a partir de él. Véase [LangChain: models][langchain-models].

La elección del proveedor y del modelo se mantiene en la configuración. Los fragmentos no fijan un modelo comercial concreto ni presuponen credenciales.

<a id="grafo"></a>

## 9. Grafo LangGraph

### 9.1. Recorrido principal

Los nodos representan responsabilidades del motor. `init_step` y `process_step` ejecutan un paso por invocación y comparten el despachador.

~~~mermaid
flowchart TD
    S["START"] --> V["Validar plan y preparar estado"]
    V --> I["INIT: ejecutar un paso"]
    I -->|"Quedan pasos"| I
    I -->|"INIT terminado"| W["Preparar colección"]
    W -->|"Transaccional"| G["GET_TRANSACTION_DATA"]
    W -->|"Sin transacciones"| P["PROCESS: ejecutar un paso"]
    G -->|"Item obtenido"| P
    G -->|"Colección agotada"| F["Finalizar ejecución"]
    P -->|"Quedan pasos"| P
    P -->|"Unidad terminada"| C["Cerrar unidad de trabajo"]
    C -->|"Transaccional"| G
    C -->|"Sin transacciones"| F
    I -->|"Error controlado"| E["Registrar fallo"]
    P -->|"Error controlado"| E
    E --> F
    F --> Z["END"]
~~~

Validación, preparación, lectura de la cola y cierre también tienen una ruta de error. El dibujo muestra las dos más habituales para conservar legibilidad; el código de montaje incluye todas.

LangGraph permite nodos que consultan estado y devuelven actualizaciones, y rutas condicionales que seleccionan el destino. Las dependencias se pueden proporcionar mediante el contexto de ejecución. Véase [LangGraph: Graph API][langgraph-api].

### 9.2. Estado y dependencias

~~~python
from dataclasses import dataclass
from typing import Any, TypedDict


class RPAState(TypedDict, total=False):
    run_id: str
    plan: dict[str, Any]

    init_index: int
    process_index: int

    global_context: dict[str, Any]
    global_outputs: dict[str, Any]

    transactions_ref: str | None
    current_transaction: dict[str, Any] | None
    transaction_outputs: dict[str, Any]

    processed_count: int
    run_status: str
    error: dict[str, Any] | None
    summary: dict[str, Any]


@dataclass
class Dependencies:
    dispatcher: Dispatcher
    transaction_store: Any
~~~

Los datos de estado deben ser serializables. Los objetos vivos, sesiones y conexiones quedan en los servicios del contexto. `global_context` guarda valores y referencias de configuración, no objetos de navegador ni secretos que deban enviarse al modelo.

No se configura un reducer acumulativo para `transaction_outputs`. El nodo que obtiene otro item lo reemplaza por `{}`. Si se añade un reducer que combina diccionarios, habrá que implementar un reemplazo explícito para limpiar el campo.

### 9.3. Funciones de enrutamiento

~~~python
def route_steps(phase: str, index_key: str):
    def route(state: RPAState) -> str:
        if state.get("error") is not None:
            return "error"

        steps = state["plan"][phase]
        if state[index_key] < len(steps):
            return "more"

        return "done"

    return route


def route_mode(state: RPAState) -> str:
    if state.get("error") is not None:
        return "error"

    if state["plan"].get("transaction") is not None:
        return "transactional"

    return "single"


def route_item(state: RPAState) -> str:
    if state.get("error") is not None:
        return "error"

    if state["current_transaction"] is None:
        return "empty"

    return "item"


def route_validation(state: RPAState) -> str:
    if state.get("error") is not None:
        return "error"

    return "ok"
~~~

Las rutas no obtienen items, no invocan agentes y no incrementan índices. Esos cambios ocurren en los nodos.

### 9.4. Construcción del grafo

~~~python
from langgraph.graph import END, START, StateGraph


def build_rpa_graph(nodes: dict, *, checkpointer=None):
    builder = StateGraph(
        RPAState,
        context_schema=Dependencies,
    )

    node_names = (
        "validate_plan",
        "init_step",
        "prepare_transactions",
        "get_transaction_data",
        "process_step",
        "complete_transaction",
        "handle_error",
        "finalize",
    )

    for name in node_names:
        builder.add_node(name, nodes[name])

    builder.add_edge(START, "validate_plan")

    builder.add_conditional_edges(
        "validate_plan",
        route_validation,
        {
            "ok": "init_step",
            "error": "handle_error",
        },
    )

    builder.add_conditional_edges(
        "init_step",
        route_steps("init", "init_index"),
        {
            "more": "init_step",
            "done": "prepare_transactions",
            "error": "handle_error",
        },
    )

    builder.add_conditional_edges(
        "prepare_transactions",
        route_mode,
        {
            "transactional": "get_transaction_data",
            "single": "process_step",
            "error": "handle_error",
        },
    )

    builder.add_conditional_edges(
        "get_transaction_data",
        route_item,
        {
            "item": "process_step",
            "empty": "finalize",
            "error": "handle_error",
        },
    )

    builder.add_conditional_edges(
        "process_step",
        route_steps("process_transaction", "process_index"),
        {
            "more": "process_step",
            "done": "complete_transaction",
            "error": "handle_error",
        },
    )

    builder.add_conditional_edges(
        "complete_transaction",
        route_mode,
        {
            "transactional": "get_transaction_data",
            "single": "finalize",
            "error": "handle_error",
        },
    )

    builder.add_edge("handle_error", "finalize")
    builder.add_edge("finalize", END)

    return builder.compile(checkpointer=checkpointer)
~~~

Cada origen con enrutamiento condicional sale mediante sus rutas declaradas. No se añade una arista fija adicional que lance otro recorrido desde el mismo nodo.

### 9.5. Qué parte falta conectar

El código anterior monta el grafo. `nodes` debe contener funciones reales para cada responsabilidad. Las siguientes secciones muestran el ejecutor compartido y la lectura del item, y especifican los contratos del resto.

Esto no constituye por sí solo una integración completa con las aplicaciones del usuario. Los adaptadores, el almacén y las comprobaciones de efecto requieren sus implementaciones concretas.

<a id="nodos"></a>

## 10. Nodos de ejecución e integración

### 10.1. Un ejecutor compartido para INIT y PROCESS

El despachador devuelve el modelo interno `StepResult` definido antes. Esta sección utiliza ese mismo contrato; no alterna entre modelos de salida y diccionarios sin normalizar.

~~~python
from langgraph.runtime import Runtime


def execute_phase_step(
    state: RPAState,
    runtime: Runtime[Dependencies],
    *,
    phase: str,
    index_key: str,
    outputs_key: str,
):
    steps = state["plan"][phase]
    index = state[index_key]

    if index >= len(steps):
        return {}

    step = steps[index]

    result = runtime.context.dispatcher.execute(
        step=step,
        state=state,
    )

    if result.status != "ok":
        transaction = state["current_transaction"]
        return {
            "error": {
                "phase": phase,
                "step_id": step["id"],
                "agent_id": step["agent_id"],
                "transaction_id": (
                    transaction["id"]
                    if transaction is not None
                    else None
                ),
                "kind": result.status,
                "message": result.message,
            }
        }

    outputs = dict(state[outputs_key])

    if step.get("save_as") is not None:
        outputs[step["save_as"]] = result.data

    return {
        index_key: index + 1,
        outputs_key: outputs,
    }


def init_step(
    state: RPAState,
    runtime: Runtime[Dependencies],
):
    return execute_phase_step(
        state,
        runtime,
        phase="init",
        index_key="init_index",
        outputs_key="global_outputs",
    )


def process_step(
    state: RPAState,
    runtime: Runtime[Dependencies],
):
    return execute_phase_step(
        state,
        runtime,
        phase="process_transaction",
        index_key="process_index",
        outputs_key="transaction_outputs",
    )
~~~

El índice avanza después de obtener una salida correcta y validada. Un fallo no incrementa el índice. La comprobación inicial permite que INIT tenga cero pasos.

En esta versión, `needs_input` detiene el proceso mediante la ruta de fallo. Una pausa humana reanudable requiere implementar una ruta de interrupción; no está incluida automáticamente por utilizar ese estado.

### 10.2. Preparación de la colección

`prepare_transactions` debe:

1. Consultar `plan.transaction`.
2. Si es `None`, mantener `current_transaction=None` y preparar el procesamiento único.
3. Si existe, resolver `source_key` en los resultados globales.
4. Verificar la estructura de los candidatos, sus campos y la clave.
5. Exigir una señal verificable de recogida completa.
6. Deduplicar, distinguir duplicados idénticos de conflictos y registrar el lote.
7. Guardar una referencia estable en `transactions_ref`.

Una representación de entrada posible es:

~~~json
{
  "items": [
    {
      "url": "https://ejemplo.com/anuncio-1"
    },
    {
      "url": "https://ejemplo.com/anuncio-2"
    }
  ],
  "collection_complete": true
}
~~~

Las URLs de este ejemplo son ficticias. El resultado real lo obtiene el agente durante INIT.

La confirmación de completitud debe apoyarse en la navegación o exportación observada. Un timeout, un error de carga o una página parcial no la sustituyen.

La preparación debe poder reconocer un lote ya registrado para la misma ejecución. Reinicializar una aplicación no debe reconstruir la cola borrando sus estados.

### 10.3. GET_TRANSACTION_DATA

~~~python
def get_transaction_data(
    state: RPAState,
    runtime: Runtime[Dependencies],
):
    item = runtime.context.transaction_store.claim_next(
        collection_ref=state["transactions_ref"],
        owner_id=state["run_id"],
        claim_key=(
            f"{state['run_id']}:{state['processed_count']}"
        ),
    )

    return {
        "current_transaction": item,
        "process_index": 0,
        "transaction_outputs": {},
    }
~~~

`claim_next` es un contrato propuesto del almacén. Devuelve `{"id": ..., "data": ...}` o `None`; debe recuperar la misma reclamación si se repite el mismo `claim_key`.

`None` significa colección cerrada y agotada. Un item temporalmente ocupado, una cola aún abierta o un fallo de lectura requieren otro tratamiento. No se convierten en finalización correcta.

El contador utilizado como clave encaja con el ejemplo secuencial que se detiene ante fallos. Si se añade continuación tras errores, múltiples trabajadores o distintos resultados terminales, conviene introducir un contador o identificador de reclamación independiente.

El fragmento muestra la llamada correcta al almacén. Su implementación o el nodo deben convertir los errores controlados al campo `error` del estado. Las excepciones inesperadas deben conservar su información y propagarse o registrarse; no se convierten en un item vacío.

### 10.4. Contratos de los nodos restantes

| Nodo | Requisitos |
| --- | --- |
| validate_plan | Validar el modelo y el catálogo. Inicializar índices, resultados, current_transaction, contadores y error para una ejecución nueva. |
| prepare_transactions | Resolver la colección, comprobar completitud, registrar el lote de forma recuperable y guardar su referencia. |
| complete_transaction | Confirmar el resultado terminal de forma idempotente, conservar salidas y evidencias y aumentar el contador una vez. |
| handle_error | Registrar fase, paso, item y tipo de fallo. Mantener la información necesaria para revisar o recuperar. |
| finalize | Construir el resumen y conservar el estado de fallo si existe. |

Los campos iniciales deben incluir `init_index=0`, `process_index=0`, `global_outputs={}`, `transactions_ref=None`, `current_transaction=None`, `transaction_outputs={}`, `processed_count=0`, `error=None` y un estado de ejecución activa.

Los campos mínimos deben estar disponibles incluso cuando falle la validación del plan: el nodo puede devolverlos junto al error, o handle_error y finalize deben tolerar su ausencia mediante valores iniciales seguros.

En el modo sin transacciones, complete_transaction cierra la ejecución única sin llamar al almacén con un item inexistente y conserva sus resultados para el resumen.

La reanudación no debe volver a aplicar esa inicialización sobre una ejecución con progreso. También debe mantenerse la configuración y versión del plan que produjo los resultados existentes.

### 10.5. Invocación

El siguiente fragmento presupone el modelo de chat, el planificador, los servicios y las funciones de integración ya configurados.

~~~python
from uuid import uuid4

from langgraph.checkpoint.memory import InMemorySaver


plan = planificador.invoke({
    "catalogo": catalogo_json,
    "solicitud": solicitud_usuario,
})

run_id = str(uuid4())

nodes = {
    "validate_plan": validate_plan,
    "init_step": init_step,
    "prepare_transactions": prepare_transactions,
    "get_transaction_data": get_transaction_data,
    "process_step": process_step,
    "complete_transaction": complete_transaction,
    "handle_error": handle_error,
    "finalize": finalize,
}

graph = build_rpa_graph(
    nodes,
    checkpointer=InMemorySaver(),
)

result = graph.invoke(
    {
        "run_id": run_id,
        "plan": plan.model_dump(mode="json"),
        "global_context": configuracion_del_proceso,
    },
    config={
        "configurable": {
            "thread_id": run_id,
        },
        "recursion_limit": 20_000,
    },
    context=Dependencies(
        dispatcher=dispatcher,
        transaction_store=transaction_store,
    ),
)
~~~

El límite mostrado es ilustrativo y debe ajustarse al volumen de nodos previsto. `recursion_limit` es una clave superior de la configuración. Un límite de pasos no reemplaza los criterios de terminación de la cola y de cada fase.

Se puede anteponer un nodo de planificación si se quiere recibir directamente la solicitud en el grafo. El resto del motor conserva la misma estructura.

<a id="errores"></a>

## 11. Resultados de negocio, errores y recuperación

### 11.1. Resultado técnico y resultado de negocio

Que una extracción se complete no significa que el item cumpla los criterios del negocio. Un anuncio puede haberse leído correctamente y quedar fuera del rango de precio.

| Situación | Tratamiento propuesto |
| --- | --- |
| Operación correcta y datos elegibles | Continuar con los pasos previstos. |
| Item fuera de criterios | Registrar descarte de negocio y cerrar según la política del proceso. |
| Campo imprescindible no verificable | Registrar revisión o resultado no verificable. |
| Fallo técnico conocido | Conservar el paso y el item; aplicar la política de recuperación. |
| Resultado externo incierto | Consultar el sistema antes de repetir la operación. |
| Capacidad o conexión ausente | Bloquear antes de ejecutar sus efectos. |

### 11.2. Alcance del grafo base

El grafo de este documento ejecuta listas secuenciales y se detiene ante un fallo controlado. No incorpora una ruta general de descarte, reintento, espera humana o compensación.

Las reglas de los casos complejos deben implementarse en operaciones con lógica determinista o en ramas explícitas del plan y del grafo. Por ejemplo, después de evaluar un anuncio, una ruta puede guardar el resultado válido o registrar la incidencia, y después cerrar el item.

Si un resultado de negocio exige saltar pasos posteriores, no basta incluir un booleano en `data`: debe existir un control que lo interprete. Tampoco basta una instrucción en lenguaje natural para garantizar una regla crítica de escritura.

### 11.3. Una operación puede realizarse antes del checkpoint

Escribir en una aplicación y guardar el avance del grafo son operaciones distintas. Una interrupción puede ocurrir entre ambas.

Por ello se necesitan:

- Identidades estables por ejecución, transacción y paso.
- Claves de negocio para localizar los efectos.
- Escrituras idempotentes o consultas de existencia.
- Reclamaciones y cierres de cola recuperables.
- Un tratamiento explícito del resultado incierto.

Ejemplo: SAP crea un borrador, pero la respuesta no llega. El adaptador consulta la referencia externa antes de crear de nuevo. Si el borrador existe y coincide, devuelve su identificador. Si se confirma su ausencia, puede repetirse la operación conforme a la política. Si no puede resolverse, el item queda pendiente de recuperación o revisión.

Un reintento genérico que repite todas las operaciones ante cualquier excepción puede duplicar efectos. La política debe depender de la capacidad y del estado observado.

### 11.4. Checkpoints y recuperación de ejecuciones

`InMemorySaver` mantiene checkpoints en memoria y no los conserva después de reiniciar el proceso. Para continuidad entre reinicios se utiliza un checkpointer persistente y un `thread_id` estable. Véase [LangGraph: persistence][langgraph-persistence].

El checkpoint no restaura automáticamente una aplicación cerrada ni una sesión de navegador perdida. Los servicios deben poder recuperar sus recursos a partir de referencias y comprobar su estado.

Si una ejecución ya terminó por una ruta controlada de error, recuperarla requiere una operación explícita que conserve el plan, los resultados y el punto del fallo. No se vuelve a iniciar el mismo trabajo aplicando la inicialización de una ejecución nueva.

<a id="operacion"></a>

## 12. Sesiones, concurrencia y trazabilidad

### 12.1. Agentes y sesiones

La definición de un agente puede compartirse. Sus recursos activos deben estar asociados a una ejecución y a una conexión concreta.

Separar sesión de aplicación e historial de conversación evita mezclar el contexto de dos items o dos procesos. Una sesión de navegador puede seguir abierta mientras cada paso recibe una instrucción con datos explícitos.

Las conexiones se resuelven por identificadores configurados. El modelo no necesita conocer contraseñas, tokens ni detalles internos de autenticación.

### 12.2. Concurrencia por recurso

La primera versión puede ejecutar todo de forma secuencial. La existencia de muchos agentes no implica que puedan actuar simultáneamente.

Dos agentes distintos pueden utilizar el mismo escritorio, pestaña, libro o sesión. Los bloqueos deben aplicarse al recurso compartido. La paralelización requiere tanto independencia de datos como aislamiento de recursos.

Las operaciones por API con recursos independientes pueden admitir concurrencia. Una aplicación de escritorio que depende del foco suele exigir coordinación exclusiva de la sesión.

### 12.3. Evidencias y métricas

Para cada paso conviene registrar:

- run_id, transaction_id, step_id y agente responsable.
- Conexión y versión de la capacidad.
- Hora de inicio y fin.
- Resultado técnico y resultado de negocio.
- Referencias a datos de entrada y salida.
- Intento y clave de operación.
- Evidencia pertinente: identificador creado, ruta guardada, lectura de comprobación o motivo de fallo.

Validar un JSON comprueba su estructura. La confirmación del efecto depende de herramientas y verificaciones de la aplicación. Una frase como «guardado correctamente» no sustituye esa comprobación.

<a id="wallapop"></a>

## 13. Aplicación del diseño al caso Wallapop

### 13.1. Reglas del caso

El conjunto final contiene Audi Q7 ubicados en Madrid con:

- Precio mayor o igual que 25.000 EUR y menor o igual que 30.000 EUR.
- Kilometraje estrictamente inferior a 200.000 km.
- Datos de año, color y descripción cuando estén disponibles.

La solicitud inicial contenía «under 200.000»; en el diseño del caso se interpreta como kilometraje. Los límites se conservan como datos y se verifican con reglas explícitas.

No se presupone qué filtros ofrece actualmente la web. El agente debe usar los controles observados y comprobar en el detalle lo que no pueda verificarse en la búsqueda.

### 13.2. Flujo de trabajo

| Momento | Responsable | Resultado |
| --- | --- | --- |
| INIT: búsqueda y recogida completa | BrowserAgent | URLs candidatas y evidencia de completitud |
| INIT: preparar el libro | ExcelAgent | Libro con estructura y controles |
| Preparar transacciones | Motor y almacén | Un item por URL estable, sin duplicados |
| GET_TRANSACTION_DATA | Motor y almacén | Un anuncio actual |
| PROCESS: extraer el detalle | BrowserAgent | Datos normalizados y referencias de origen |
| Evaluar reglas | Lógica de negocio | Elegible, descartado, no verificable o no disponible |
| Guardar resultado o incidencia | ExcelAgent | Registro por clave URL y confirmación del guardado |
| Cerrar item | Motor y almacén | Resultado terminal persistido |

La evaluación de reglas y su enrutamiento deben implementarse para este proceso; el grafo base muestra la estructura en la que se incorporan.

### 13.3. Libro y colección

La versión compleja del caso utiliza `wallapop.xlsx` con cuatro hojas:

| Hoja | Finalidad |
| --- | --- |
| Control | Criterios, identificación del lote y completitud de la recogida |
| Transacciones | URL, estado, intentos y error de cada item |
| Resultados | URL, precio, año, kilómetros, color, descripción y fecha de consulta |
| Incidencias | Motivos de descarte, ausencia de datos o problemas del anuncio |

La ruta debe resolverse en el Escritorio real del usuario del equipo ejecutor. No se presupone que `~/Desktop` sea siempre la ruta válida.

La URL sirve como clave de escritura. Un reintento actualiza la fila existente. Si un anuncio deja de cumplir los criterios al volver a comprobarlo durante el mismo lote, se aplica la regla del caso para retirarlo de los resultados válidos y conservar la incidencia.

Un año, color o descripción ausente queda vacío. Si no puede verificarse un criterio obligatorio, el anuncio no se presenta como válido.

<a id="casos"></a>

## 14. Los cinco casos complejos

El anexo conserva las solicitudes y los planes funcionales completos de los cinco escenarios anteriores. La siguiente tabla resume por qué cada uno utiliza o no transacciones.

| Caso | Modo | Unidad de trabajo | Almacenamiento del ejemplo | Punto principal |
| --- | --- | --- | --- | --- |
| Audi Q7 en Wallapop | Transaccional | Anuncio identificado por URL | Excel | Recogida completa antes del procesamiento |
| Facturas de compra | Transaccional | Documento identificado por DocumentId | Cola | Validación, duplicados y borrador idempotente |
| Pedidos con varias líneas | Transaccional | Pedido completo por NumeroPedido | Memoria | Agrupación y reserva completa del pedido |
| Cierre mensual | Ejecución única | Consolidación global | Sin colección de transacciones | Agregación, divisas, presupuesto y controles |
| Conciliación de envíos | Ejecución única | Comparación global entre dos fuentes | Sin colección de transacciones | Último evento y unión completa |

En facturas, la tolerancia monetaria es 0,02 EUR inclusive. El caso exige comprobar identidad técnica y de negocio y crear únicamente un borrador en el ERP.

En pedidos, la reserva atómica es una capacidad expresamente supuesta por el escenario. Si el ERP real no la ofrece, el plan necesita rediseñarse; el agente no puede garantizarla mediante instrucciones.

El cierre mensual utiliza aritmética decimal y reglas de redondeo definidas. La conciliación de envíos utiliza equivalencias explícitas de estados y verifica la completitud de las exportaciones.

Los agentes que podrían intervenir dependen del catálogo: Excel, navegador, ERP, documentos o sistema de archivos. Las transformaciones y comprobaciones aritméticas pueden implementarse mediante código determinista con la misma interfaz de ejecución.

<a id="implementacion"></a>

## 15. Orden de implementación y comprobaciones

### 15.1. Primera versión

1. Mantener BrowserAgent y ExcelAgent como primeras entradas del registro.
2. Definir sus capacidades reales y modelos de entrada y salida.
3. Implementar los adaptadores y el despachador.
4. Actualizar el planificador y los ejemplos al esquema Step.
5. Implementar el almacén de transacciones con una interfaz única.
6. Conectar los nodos del grafo.
7. Ejecutar primero un caso pequeño con datos y efectos verificables.
8. Añadir persistencia y recuperación conforme a los requisitos del despliegue.

Para incorporar otra aplicación se implementan su agente o ejecutor, el adaptador, las capacidades, los contratos y las conexiones. No se añade una rama del grafo por cada aplicación.

### 15.2. Casos de comprobación relevantes

| Comprobación | Resultado esperado |
| --- | --- |
| INIT vacío | Se continúa sin invocar un agente de inicialización |
| Proceso sin transacciones | El procesamiento se ejecuta una sola vez |
| Colección transaccional vacía y cerrada | Se termina sin procesar items |
| Dos transacciones | El índice y las salidas del item se reinician entre ambas |
| Agente, capacidad o conexión inexistente | El plan queda bloqueado antes de sus efectos |
| Referencia de entrada inexistente | Se comunica un error, sin inventar datos |
| Error de recogida | No se declara colección completa |
| Fallo de un paso | No se incrementa su índice ni se cierra el item como correcto |
| Escritura realizada con respuesta incierta | Se consulta el efecto antes de repetir |
| Repetición de una reclamación | Se recupera el mismo item para la misma clave |
| Guardado del resultado fallido | La unidad no se marca como completada |
| Restauración de aplicación | Se conservan lote y progreso |

Estos son criterios de aceptación para la implementación. No acreditan pruebas reales contra las aplicaciones citadas.

### 15.3. Evoluciones posteriores

Cuando exista una necesidad concreta pueden incorporarse ramas por resultado de negocio, reintentos por capacidad, pausas humanas reanudables, workers concurrentes, control de versiones del catálogo y selección de agentes bajo demanda.

La versión base ya separa esas responsabilidades para permitir su incorporación, pero no las implementa por el hecho de declararlas.

<a id="fuentes"></a>

## 16. Fuentes oficiales y alcance de los ejemplos

Documentación consultada el 13 de noviembre de 2026:

1. [Pydantic: fields][pydantic-fields]. Listas, defaults y valores opcionales.
2. [Pydantic: validators][pydantic-validators]. Validación de campos y modelos.
3. [LangChain: models][langchain-models]. Modelos de chat y salida estructurada.
4. [LangChain: messages][langchain-messages]. Mensajes de ejemplo.
5. [LangChain: structured output][langchain-structured]. Contratos de salida de agentes.
6. [LangChain: subagents][langchain-subagents]. Delegación y descubrimiento.
7. [LangGraph: Graph API][langgraph-api]. Estado, nodos, rutas y contexto.
8. [LangGraph: persistence][langgraph-persistence]. Checkpoints y continuidad.

La distribución de responsabilidades, los identificadores de capacidad, las interfaces de cola y los modelos de dominio constituyen la propuesta de arquitectura de este documento.

En esta edición se ha comprobado la sintaxis de los 11 bloques Python, la estructura de los 6 bloques JSON, los enlaces internos y los modelos Pydantic de ambos modos. También se han ejercitado las funciones de enrutamiento y los nodos de pasos con servicios simulados. Estas comprobaciones no equivalen a una ejecución integrada de LangGraph: LangGraph y LangChain Core no estaban instalados en el entorno de revisión.

Los fragmentos muestran contratos e integración. Requieren los agentes, el catálogo, los nodos y el almacén concretos. No se ha ejecutado una automatización contra Wallapop, Excel, SAP u otras aplicaciones al elaborar este documento.

Los casos del anexo son escenarios funcionales. Las conexiones, archivos y capacidades que describen forman parte de sus supuestos; no declaran recursos existentes en el equipo del lector.

[pydantic-fields]: https://docs.pydantic.dev/latest/concepts/fields/
[pydantic-validators]: https://docs.pydantic.dev/latest/concepts/validators/
[langchain-models]: https://docs.langchain.com/oss/python/langchain/models
[langchain-messages]: https://docs.langchain.com/oss/python/langchain/messages
[langchain-structured]: https://docs.langchain.com/oss/python/langchain/structured-output
[langchain-subagents]: https://docs.langchain.com/oss/python/langchain/multi-agent/subagents
[langgraph-api]: https://docs.langchain.com/oss/python/langgraph/graph-api
[langgraph-persistence]: https://docs.langchain.com/oss/python/langgraph/persistence

<a id="anexo"></a>

## 17. Anexo: solicitudes y planes funcionales completos

Se conservan los cinco casos funcionales del archivo de ejemplos anterior. Cada caso incluye la solicitud completa, la unidad de trabajo y las tareas por fase. Son planes funcionales con instrucciones de texto: para utilizarlos con el modelo delegado de la sección 5, hay que convertir las tareas a objetos Step, declarar sus datos y añadir source_key cuando corresponda. No se presentan como JSON directamente válido del esquema delegado.

Las rutas, periodos, conexiones y capacidades descritas pertenecen a los escenarios. Las solicitudes y las tareas se reproducen sin sustituir sus límites o reglas de negocio.

<a id="caso-wallapop"></a>

### 17.1. Wallapop: Audi Q7 en Madrid

#### Solicitud completa

~~~text
Accede a https://www.wallapop.es/, acepta el aviso de cookies si aparece y
busca anuncios de Audi Q7 situados en el municipio de Madrid. Solo deben
aparecer en los resultados finales vehículos con precio entre 25000 y
30000 euros, ambos incluidos, y kilometraje estrictamente inferior a
200000 km. Conserva anuncios candidatos aunque algún criterio solo pueda
comprobarse en la página de detalle.

Primero recorre todos los resultados accesibles de la búsqueda y guarda sus
URLs; después procesa los anuncios uno a uno. Adapta la navegación a los
controles que tenga realmente la web: páginas, cargar más o desplazamiento.
No interpretes un error de carga como el final de los resultados. Si la web
no ofrece un filtro exacto de ubicación o kilometraje, compruébalo en el
detalle. No inventes anuncios ni completes datos a partir de suposiciones.

Utiliza wallapop.xlsx en el Escritorio real del usuario del equipo ejecutor,
con las hojas Control, Transacciones, Resultados e Incidencias. Control debe
conservar los filtros del lote y si la recopilación terminó. Transacciones
debe guardar una URL estable por anuncio, su estado, intentos y error. Evita
URLs duplicadas y conserva el progreso al reanudar la misma ejecución.

Resultados debe contener URL, Precio, Anio, Kilometros, Color, Descripcion
y FechaConsulta. Guarda precio y kilometraje como números, la descripción
completa y FechaConsulta en formato ISO 8601 con zona horaria. Si falta año,
color o descripción, deja ese campo vacío. Si no se puede comprobar modelo,
ubicación, precio o kilometraje, registra NO_VERIFICABLE en Incidencias y no
incluyas el anuncio en Resultados. Un anuncio fuera de los criterios se
registra como DESCARTADO y uno eliminado o vendido como NO_DISPONIBLE.

Guarda una única fila de resultado por URL; los reintentos deben actualizar
esa fila en lugar de duplicarla. Registra las incidencias por URL y motivo.
Si una URL deja de cumplir los criterios al volver a comprobarla durante
esta ejecución, retira su fila del conjunto de resultados válidos y registra
el motivo. Guarda el libro antes de dar por terminada cada transacción.
~~~

#### Definición de transacción

~~~json
{
  "item_description": "Un anuncio candidato de Audi Q7 identificado por su URL estable.",
  "input_fields": [
    "url"
  ],
  "unique_key": "url",
  "storage": "excel"
}
~~~

#### INIT

1. Resolver el Escritorio del usuario del equipo ejecutor y localizar wallapop.xlsx.

2. Preparar las hojas Control, Transacciones, Resultados e Incidencias con los campos solicitados,
   conservando el progreso del mismo lote si se reanuda.

3. Abrir Wallapop y aceptar el aviso de cookies si aparece.

4. Buscar Audi Q7, configurar Madrid y aplicar los filtros disponibles de precio y kilometraje,
   reservando para el detalle cualquier criterio que no pueda expresarse exactamente.

5. Recorrer todos los resultados accesibles mediante los controles observados, extrayendo referencias de
   anuncios sin iniciar todavía su procesamiento detallado.

6. Guardar en Transacciones un item pendiente por URL estable distinta, preservando el identificador del
   anuncio al eliminar parámetros de seguimiento.

7. Reutilizar los items ya registrados al reanudar la recopilación y detener la preparación si un error
   impide confirmar que se alcanzó el final de los resultados.

8. Guardar los filtros del lote y el indicador de recopilación completa en Control antes de habilitar el
   consumo de transacciones.

#### GET_TRANSACTION_DATA

1. Obtener de la hoja Transacciones una URL pendiente del lote preparado y asignarla a
   current_transaction.

2. Marcar el item seleccionado como en procesamiento y guardar su estado; si la recopilación terminó y no
   quedan pendientes, devolver current_transaction igual a null.

#### PROCESS_TRANSACTION

1. Abrir current_transaction.url y esperar a que el contenido del anuncio se cargue correctamente.

2. Comprobar la disponibilidad del anuncio; si está eliminado o vendido, registrar NO_DISPONIBLE y
   retirar cualquier resultado previo de esa URL antes de guardar y cerrar el item.

3. Extraer modelo, ubicación, precio, año, kilometraje, color, descripción completa y la fecha de
   consulta con zona horaria.

4. Normalizar precio y kilometraje interpretando las unidades y los separadores del formato observado,
   sin sustituir valores desconocidos por cero.

5. Comprobar que el modelo es Audi Q7, la ubicación pertenece al municipio de Madrid, el precio está
   entre 25000 y 30000 euros inclusive y el kilometraje es menor de 200000 km.

6. Registrar NO_VERIFICABLE cuando falte evidencia para comprobar algún criterio obligatorio, retirar su
   resultado previo si existe y finalizar el item después de guardar el motivo.

7. Registrar DESCARTADO cuando algún criterio obligatorio se incumpla, retirar su resultado previo si
   existe y finalizar el item después de guardar el motivo.

8. Preparar los campos de un anuncio válido, conservando la descripción completa y dejando vacíos año,
   color o descripción cuando no estén disponibles.

9. Insertar o actualizar una sola fila de Resultados identificada por current_transaction.url con URL,
   Precio, Anio, Kilometros, Color, Descripcion y FechaConsulta.

10. Guardar wallapop.xlsx y comprobar que el resultado de la URL actual quedó persistido sin filas
    duplicadas.

11. Marcar la transacción como completada después de confirmar el guardado, conservando cualquier error
    técnico para la recuperación del mismo item.

<a id="caso-facturas"></a>

### 17.2. Facturas de compra y borradores en ERP

#### Solicitud completa

~~~text
Procesa las facturas del manifiesto /datos/facturas/manifest.csv. Sus columnas
son DocumentId y RutaPdf: DocumentId es la identidad técnica estable del documento
y RutaPdf es la ruta completa de su PDF. Utiliza la cola ya configurada
facturas_compra y trabaja únicamente con el lote de esta ejecución.

Recopila todos los registros antes de procesarlos. Dos filas idénticas con el
mismo DocumentId y RutaPdf representan un solo item. Si falta DocumentId o RutaPdf,
o un DocumentId apunta a rutas diferentes, detén la preparación indicando las
filas conflictivas. Al recuperar la ejecución, conserva los items y estados ya
registrados. Un PDF que no pueda abrirse se resolverá como revisión de ese item.

Las fuentes de contraste son /datos/proveedores.xlsx, hoja Proveedores, con
NIF y Activo, donde Activo contiene SI o NO; y /datos/pedidos_compra.xlsx, hoja
Pedidos, con NumeroPedido, NIFProveedor, ImporteAutorizado y Moneda. Sus claves
NIF y NumeroPedido deben ser únicas tras quitar espacios exteriores; normaliza
los NIF quitando espacios y usando mayúsculas. Una clave duplicada o una columna
obligatoria ausente en estos maestros impide comenzar el lote.

El ERP de compras y la herramienta OCR ya están configurados. De cada PDF extrae
NIF, NumeroFactura, Fecha, NumeroPedido, Moneda, Base, Impuestos y Total; utiliza
OCR si no contiene texto utilizable. Las fechas de las facturas siguen dd/MM/yyyy
y los importes usan coma decimal y punto de miles. Guarda fechas normalizadas a
AAAA-MM-DD e importes como números finitos y utiliza aritmética decimal para
las comparaciones monetarias. No inventes valores no legibles con seguridad.

Solo son elegibles los documentos con todos esos campos verificables, un
proveedor activo, un pedido existente del mismo NIF, moneda EUR en factura y
pedido, Base e Impuestos no negativos, Total mayor que cero e ImporteAutorizado
finito y positivo. La diferencia
absoluta entre Base + Impuestos y Total, y entre Total e ImporteAutorizado,
debe ser menor o igual que 0,02 EUR en ambos casos. No se admiten facturas
parciales: cada pedido autoriza una sola factura no anulada.

Antes de crear nada, consulta el ERP por referencia externa DocumentId y por la
clave de negocio NIF + NumeroFactura. Si ambas consultas devuelven registros,
deben identificar el mismo ERP_ID; múltiples coincidencias o referencias
contradictorias producen REVISION. Si el registro existente tiene el mismo
NIF, NumeroFactura, pedido, fecha y moneda y un total dentro de la tolerancia de 0,02 EUR, registra
YA_EXISTE y conserva su ERP_ID. Si la identidad coincide pero cambian esos datos,
o el pedido tiene otra factura no anulada con una clave de negocio diferente,
registra REVISION sin crear otro registro. Los campos ausentes, documentos
ilegibles y demás incumplimientos también producen REVISION con sus motivos.

Para una factura elegible y nueva, crea exclusivamente un borrador en el ERP,
sin contabilizarlo ni ordenar pagos. La función configurada de creación acepta
DocumentId como referencia externa única e idempotente. Si se interrumpe la
respuesta, consulta esa referencia antes de reintentar: reutiliza un borrador
confirmado; reintenta con la misma referencia solo si se confirma su ausencia.
Si no puedes determinar el resultado, registra ERROR_TECNICO y solicita la
gestión del fallo al ejecutor sin lanzar otra creación a ciegas.

Guarda una fila por DocumentId en /datos/control_facturas.xlsx, hoja Control,
con DocumentId, RutaPdf, NIF, NumeroFactura, Fecha, NumeroPedido, Moneda, Base,
Impuestos, Total, Resultado, ERP_ID y Motivo. Resultado admite CREADO, YA_EXISTE,
REVISION o ERROR_TECNICO. Deja vacíos los datos no conocidos, actualiza la misma
fila al reintentar y conserva los resultados previos. Guarda y verifica el Excel
antes de cerrar el item: CREADO, YA_EXISTE y REVISION son resultados terminales
de negocio; un ERROR_TECNICO se comunica como fallo técnico. Si el guardado falla,
no marques el item como completado. No hagas bucles sobre otras facturas dentro
del procesamiento del item actual.
~~~

#### Definición de transacción

~~~json
{
  "item_description": "Un documento del manifiesto de facturas, identificado por DocumentId, que debe validarse y, si corresponde, registrarse como borrador en el ERP.",
  "input_fields": [
    "DocumentId",
    "RutaPdf"
  ],
  "unique_key": "DocumentId",
  "storage": "queue"
}
~~~

#### INIT

1. Leer /datos/facturas/manifest.csv y comprobar que contiene DocumentId y RutaPdf sin valores vacíos;
   detener la preparación con las filas afectadas si un DocumentId referencia rutas diferentes.

2. Cargar los maestros de proveedores y pedidos de compra, validar sus columnas y normalizar sus claves;
   detener el lote si NIF o NumeroPedido no son únicos en el maestro correspondiente.

3. Comprobar el acceso al ERP de compras, la herramienta OCR, la cola facturas_compra y la ubicación de
   salida, utilizando la configuración existente.

4. Preparar la hoja Control de /datos/control_facturas.xlsx con las columnas solicitadas y conservar las
   filas existentes para poder actualizar por DocumentId.

5. Deduplicar las filas idénticas del manifiesto por DocumentId y RutaPdf, sin abrir todavía el contenido
   de todas las facturas.

6. Registrar en el lote actual de facturas_compra un item pendiente por DocumentId con su RutaPdf,
   reutilizando los items ya creados y sus estados si se recupera esta ejecución.

7. Comprobar que todos los documentos únicos del manifiesto están registrados en el lote y marcar la
   recopilación como completa antes de consumirlo.

#### GET_TRANSACTION_DATA

1. Comprobar que la recopilación del lote actual está completa antes de solicitar una factura pendiente.

2. Obtener un único item pendiente de ese lote en facturas_compra, asignarlo a current_transaction y
   registrarlo como en procesamiento.

3. Devolver current_transaction igual a null cuando la recopilación esté completa y no queden items
   pendientes en el lote.

#### PROCESS_TRANSACTION

1. Abrir current_transaction.RutaPdf; si el documento no está disponible o no puede leerse, establecer
   REVISION con el motivo y pasar al registro del resultado.

2. Extraer NIF, NumeroFactura, Fecha, NumeroPedido, Moneda, Base, Impuestos y Total del PDF actual,
   utilizando OCR cuando su texto no sea utilizable.

3. Normalizar NIF, identificadores, fecha e importes finitos con los formatos indicados; establecer
   REVISION si falta un campo obligatorio o no puede verificarse sin inventar información, omitiendo en
   ese caso la creación en el ERP.

4. Contrastar el NIF y NumeroPedido de la factura con sus maestros y verificar proveedor activo,
   coincidencia de proveedor, moneda EUR, Base e Impuestos no negativos, Total positivo e
   ImporteAutorizado finito y positivo; registrar como REVISION cualquier incumplimiento.

5. Comprobar mediante aritmética decimal que las diferencias absolutas entre Base más Impuestos y Total,
   y entre Total e ImporteAutorizado, no superan 0,02 EUR; registrar REVISION con las diferencias si se
   incumple cualquiera de las dos condiciones.

6. Para una factura elegible, consultar el estado actual del ERP por current_transaction.DocumentId y por
   la clave NIF más NumeroFactura.

7. Si las consultas del ERP identifican un único registro coherente con NIF, NumeroFactura, pedido,
   fecha, moneda y total de la factura, establecer YA_EXISTE y recuperar su ERP_ID; si las identidades o
   datos son contradictorios, establecer REVISION.

8. Para una factura nueva y elegible, verificar que el pedido no tiene otra factura no anulada con una
   clave de negocio distinta; si la tiene, establecer REVISION y omitir la creación.

9. Crear únicamente el borrador de la factura que siga siendo nueva y elegible, usando
   current_transaction.DocumentId como referencia externa idempotente, sin contabilizar ni ordenar pagos.

10. Ante una respuesta interrumpida, consultar la referencia externa antes de reintentar: reutilizar el
    registro confirmado, reintentar con la misma referencia solo tras confirmar su ausencia, o establecer
    ERROR_TECNICO si el efecto de la operación sigue sin poder determinarse.

11. Si se ha creado o recuperado un registro, confirmar en el ERP su identidad y datos y conservar su
    ERP_ID; establecer CREADO para una creación confirmada o YA_EXISTE para un registro previo
    coincidente.

12. Preparar el resultado de la factura actual con los campos solicitados, su resultado de negocio y los
    motivos concretos, dejando vacíos los datos no conocidos.

13. Insertar o actualizar en la hoja Control de /datos/control_facturas.xlsx la única fila
    correspondiente a current_transaction.DocumentId, sin alterar los resultados de otras facturas.

14. Guardar el libro y comprobar que los datos y el resultado de la factura actual han quedado
    persistidos; si falla el guardado, comunicar el error sin marcar la transacción como completada.

15. Cerrar el item actual con su resultado terminal de negocio cuando sea CREADO, YA_EXISTE o REVISION, o
    comunicar el fallo técnico al ejecutor cuando sea ERROR_TECNICO, después de guardar el resultado.

<a id="caso-pedidos"></a>

### 17.3. Pedidos completos con varias líneas

#### Solicitud completa

~~~text
Lee /datos/pedidos.xlsx, hoja Pedidos, con las columnas NumeroPedido, Linea,
SKU, Cantidad y Almacen. Procesa cada pedido completo como una unidad: todas las
filas con el mismo NumeroPedido pertenecen al mismo pedido. Guarda en memoria
la colección completa de pedidos antes de procesar el primero, incluyendo las
líneas y las referencias físicas de sus filas del Excel. No ordenes ni elimines
filas del libro y conserva la colección mientras la ejecución siga activa,
incluidas las reinicializaciones de aplicaciones. Si el proceso completo se
reinicia y se pierde la memoria, reconstruye la colección desde el Excel y
consulta las reservas existentes antes de volver a solicitar cada operación.

La ausencia de una columna obligatoria o de NumeroPedido en una fila impide
preparar el lote: informa de la incidencia antes de crear transacciones. Dentro
de cada pedido, Linea debe estar informada y ser única, SKU y Almacen deben estar informados y
Cantidad debe ser un entero mayor que cero. Una Linea repetida, aunque tenga
los mismos datos, o cualquier otro incumplimiento deja el pedido en REVISION.
Normaliza los identificadores quitando espacios exteriores, sin eliminar ceros
iniciales. Si distintas líneas válidas comparten SKU y Almacen, suma sus
cantidades para comprobar y reservar el total necesario de esa combinación.

El ERP logístico está configurado y tiene sesión iniciada. Permite consultar
artículos, almacenes, stock disponible y reservas por una clave externa. Ofrece
una operación de reserva atómica para todas las combinaciones SKU/Almacen de un
pedido: confirma todo o no reserva nada, incluso si el stock cambia después de
consultarlo. La clave externa idempotente de esa operación es NumeroPedido.
Solo debes reservar stock; no debes crear expediciones ni confirmar envíos.

Antes de solicitar una reserva, consulta NumeroPedido en el ERP. Si ya existe
una reserva activa con las mismas combinaciones y cantidades, reutiliza su ID
y establece RESERVADO. Si existe una reserva cancelada o con datos diferentes,
registra REVISION sin modificarla. Un SKU o almacén desconocido también produce
REVISION. Si no existe reserva, consulta stock actual para todas las combinaciones;
si alguna no tiene suficiente, establece PENDIENTE_STOCK y explica los faltantes
sin realizar reservas parciales. Si hay stock, solicita la reserva atómica.
Si la operación rechaza por stock insuficiente, el resultado también es
PENDIENTE_STOCK sin reserva parcial.

Si la respuesta de creación se interrumpe, consulta por NumeroPedido antes de
reintentar. Reutiliza la reserva confirmada si coincide; vuelve a solicitarla
con la misma clave solo si el ERP confirma que no existe; si no puedes resolver
si se creó, registra ERROR_TECNICO para que lo gestione el ejecutor y no repitas
la creación a ciegas.

Añade a la hoja Pedidos, si faltan, las columnas Estado, ReservaID y Motivo.
Actualiza todas las filas del pedido con el mismo resultado: RESERVADO,
PENDIENTE_STOCK, REVISION o ERROR_TECNICO. ReservaID solo se rellena con una
reserva activa coincidente y confirmada; en otros resultados queda vacío.
Antes de escribir, comprueba que las filas conservan sus NumeroPedido, Linea,
SKU, Cantidad y Almacen originales; si han cambiado, comunica error técnico
sin sobrescribirlas ni cancelar automáticamente una reserva confirmada. Conserva los demás
pedidos y columnas, y guarda y verifica el Excel antes de cerrar el item.
Si el guardado falla, no marques la transacción como completada. Los tres
resultados de negocio RESERVADO, PENDIENTE_STOCK y REVISION son terminales para
este intento; ERROR_TECNICO se comunica como fallo técnico. Al reintentar, consulta
siempre el ERP para evitar reservar dos veces el mismo pedido.
~~~

#### Definición de transacción

~~~json
{
  "item_description": "Un pedido completo identificado por NumeroPedido, con todas sus líneas y filas de origen, cuya reserva debe resolverse de forma indivisible.",
  "input_fields": [
    "NumeroPedido",
    "lineas",
    "filas"
  ],
  "unique_key": "NumeroPedido",
  "storage": "memory"
}
~~~

#### INIT

1. Abrir la hoja Pedidos de /datos/pedidos.xlsx y verificar las columnas NumeroPedido, Linea, SKU,
   Cantidad y Almacen; detener la preparación si falta alguna o alguna fila de datos carece de
   NumeroPedido.

2. Comprobar la sesión del ERP logístico y el acceso a las consultas y a la reserva atómica con clave
   externa idempotente configuradas.

3. Preparar las columnas Estado, ReservaID y Motivo en la hoja Pedidos sin borrar resultados ni modificar
   las demás columnas o el orden de las filas.

4. Leer todas las filas de origen y normalizar los identificadores quitando espacios exteriores,
   conservando ceros iniciales y referencias físicas de fila.

5. Agrupar las filas por NumeroPedido y conservar en cada grupo sus líneas completas y referencias de
   fila, sin tratar cada línea como una transacción.

6. Crear en memoria un item pendiente por NumeroPedido con los campos NumeroPedido, lineas y filas,
   reutilizando la colección y sus estados si ya se había preparado en esta ejecución.

7. Verificar que cada pedido único del Excel está representado en la colección y registrar que la
   recopilación está completa.

#### GET_TRANSACTION_DATA

1. Comprobar que la colección de pedidos está completa antes de obtener un nuevo item.

2. Obtener un único pedido pendiente de la colección en memoria, asignarlo a current_transaction y
   marcarlo como en procesamiento.

3. Devolver current_transaction igual a null cuando la recopilación esté completa y no queden pedidos
   pendientes.

#### PROCESS_TRANSACTION

1. Obtener NumeroPedido, lineas y filas de current_transaction para trabajar exclusivamente con el pedido
   actual.

2. Validar que todas las líneas del pedido tienen SKU y Almacen, cantidades enteras positivas y valores
   Linea informados y únicos; establecer REVISION con los motivos y pasar al registro del resultado, sin
   solicitar reservas, si alguna línea incumple las reglas.

3. Para un pedido válido, agrupar internamente sus líneas por SKU y Almacen y sumar las cantidades
   requeridas de cada combinación.

4. Para un pedido válido, consultar en el ERP la reserva asociada a current_transaction.NumeroPedido
   antes de solicitar cualquier operación de reserva.

5. Si existe una reserva activa con las combinaciones y cantidades solicitadas, reutilizar su ID y
   establecer RESERVADO sin crear otra.

6. Si la reserva existente está cancelada o sus datos difieren del pedido, establecer REVISION y omitir
   cualquier modificación o nueva reserva.

7. Para un pedido válido sin reserva existente, verificar que todos sus SKU y almacenes existen en el
   ERP; establecer REVISION si alguna referencia es desconocida.

8. Consultar el stock disponible actual de todas las combinaciones SKU y Almacen elegibles; si alguna es
   insuficiente, establecer PENDIENTE_STOCK con sus faltantes y omitir la reserva del pedido completo.

9. Solicitar la reserva atómica únicamente cuando el pedido siga siendo elegible, usando NumeroPedido
   como clave idempotente y todas sus cantidades agrupadas; si el ERP rechaza por falta de stock,
   establecer PENDIENTE_STOCK sin reserva parcial.

10. Ante una respuesta interrumpida, consultar la clave externa antes de reintentar, reutilizar una
    reserva confirmada coincidente o repetir la misma solicitud solo tras confirmar su ausencia;
    establecer ERROR_TECNICO si el resultado continúa siendo desconocido.

11. Preparar Estado, ReservaID y Motivo del pedido, asignando RESERVADO solo a una reserva activa
    coincidente y confirmada, y dejando ReservaID vacío en los demás resultados.

12. Comprobar que las referencias de current_transaction.filas conservan los NumeroPedido, Linea, SKU,
    Cantidad y Almacen originales; comunicar error técnico sin sobrescribirlas ni cancelar
    automáticamente una reserva confirmada si los datos han cambiado.

13. Actualizar Estado, ReservaID y Motivo en todas las filas del pedido actual con el mismo resultado,
    conservando los demás pedidos y columnas.

14. Guardar /datos/pedidos.xlsx y verificar los valores escritos en las filas del pedido actual; si falla
    el guardado, comunicar el error sin marcar la transacción como completada.

15. Cerrar el item actual con el resultado de negocio RESERVADO, PENDIENTE_STOCK o REVISION, o comunicar
    el fallo técnico al ejecutor si el resultado es ERROR_TECNICO, después de guardar el resultado.

<a id="caso-resumen"></a>

### 17.4. Cierre mensual global de ventas

#### Solicitud completa

~~~text
Preparar en una sola ejecución el cierre global de octubre de 2026, desde el
2026-10-01 hasta el 2026-10-31 inclusive, sin crear transacciones por archivo,
empresa ni fila y sin modificar las fuentes.

Fuentes locales:
- Todos los CSV de /datos/cierre_octubre_2026/ventas/ contienen MovimientoID,
  Fecha, Empresa, Moneda, ImporteNeto y Coste.
- Todos los CSV de /datos/cierre_octubre_2026/devoluciones/ contienen las mismas
  columnas. Sus importes se expresan como magnitudes positivas: deben restarse
  de las ventas y de sus costes para obtener los resultados netos.
- /datos/cierre_octubre_2026/presupuestos.csv contiene Periodo, Empresa,
  PresupuestoVentasEUR y PresupuestoMargenEUR. Periodo utiliza AAAA-MM.
- /datos/cierre_octubre_2026/tipos_cambio.csv contiene Fecha, Moneda, Empresa y
  EURPorUnidad: euros equivalentes a una unidad de la moneda indicada.
Todos los CSV usan UTF-8, punto y coma, fechas AAAA-MM-DD y punto decimal.
Recortar espacios en identificadores y empresas, y convertir Moneda a mayúsculas.
Conservar las referencias de archivo y número de fila de los datos leídos.
Realizar cálculos y comparaciones monetarias mediante aritmética decimal, sin
coma flotante binaria.

Validaciones y reglas:
1. Debe existir al menos un CSV de ventas, uno de devoluciones y ambos archivos
   auxiliares. Un CSV válido con solo encabezados representa cero movimientos.
   Archivos ausentes, ilegibles o sin columnas obligatorias son errores bloqueantes.
2. MovimientoID y Empresa deben ser no vacíos; Fecha válida; Moneda no vacía;
   ImporteNeto y Coste numéricos, finitos y mayores o iguales a cero. Los registros
   válidos fuera de octubre se excluyen y se cuentan como FUERA_PERIODO. Los
   campos inválidos o ausentes generan incidencias bloqueantes, sin corregirlos
   ni sustituirlos por cero.
3. La clave de los movimientos es (TipoMovimiento, Empresa, MovimientoID), donde
   TipoMovimiento es VENTA o DEVOLUCION según la carpeta de origen. Duplicados
   con la misma Fecha, Moneda e importes numéricos se cuentan una sola vez y
   conservan todas sus referencias de origen. Si difieren, registrar conflicto
   bloqueante; no elegir arbitrariamente una versión.
4. EURPorUnidad debe ser positivo y finito. Para monedas distintas de EUR, exigir
   correspondencia exacta por (Fecha, Moneda, Empresa); no utilizar el cambio de
   otra fecha, moneda o empresa. Para EUR utilizar exactamente 1. Duplicados
   de una clave de cambio con igual valor se consolidan; valores distintos o
   un cambio EUR distinto de 1 son bloqueantes. No interpretar un cambio ausente.
5. Para octubre, debe existir un presupuesto por cada empresa de los movimientos.
   Ambos presupuestos deben ser numéricos, finitos y no negativos. Duplicados de
   (Periodo, Empresa) con importes iguales se consolidan; importes distintos o
   presupuestos ausentes son bloqueantes. Incluir también empresas con presupuesto
   de octubre que no tengan movimientos, con importes reales iguales a cero.
6. Aplicar signo +1 a ventas y -1 a devoluciones. Convertir ImporteNeto y Coste a
   EUR por movimiento y redondear cada importe convertido a dos decimales con
   redondeo decimal de mitades hacia arriba. Agregar estos importes ya redondeados.
   VentasNetasEUR es la suma de importes netos con signo; CosteNetoEUR es la suma
   de costes con signo; MargenEUR es VentasNetasEUR menos CosteNetoEUR.
7. CumplimientoVentasPct y CumplimientoMargenPct son el real dividido por su
   presupuesto, multiplicado por 100, con dos decimales. Si el presupuesto es
   cero, dejar ese porcentaje vacío y registrar aviso PRESUPUESTO_CERO; no es
   un error bloqueante. Comprobar detalle contra resumen con tolerancia absoluta
   de 0.01 EUR inclusive. Una diferencia superior es bloqueante.

Generar /datos/cierre_octubre_2026/cierre_octubre_2026.xlsx con cuatro hojas:
- Detalle: TipoMovimiento, MovimientoID, Fecha, Empresa, Moneda, ImporteNeto,
  Coste, TipoCambio, Signo, ImporteNetoEUR, CosteEUR, MargenEUR y Origenes.
- Resumen: Periodo, Empresa, VentasNetasEUR, CosteNetoEUR, MargenEUR,
  PresupuestoVentasEUR, PresupuestoMargenEUR, CumplimientoVentasPct y
  CumplimientoMargenPct.
- Control: Control, Valor y Estado; incluir archivos y filas leídos, filas fuera
  de periodo, duplicados eliminados, movimientos finales, empresas, número de
  incidencias bloqueantes, verificaciones aritméticas y estado general.
- Incidencias: Severidad, Codigo, Archivo, Fila, Empresa, MovimientoID y Descripcion.
Los campos de identificación que no existan en una incidencia quedan vacíos.
Si existe cualquier error bloqueante, generar Control e Incidencias con estado
general BLOQUEADO y dejar Detalle y Resumen solo con sus encabezados. Si no hay
bloqueantes, generar el cierre con estado COMPLETO; los avisos permanecen visibles.
Escribir primero cierre_octubre_2026.temporal.xlsx en la misma carpeta, verificarlo
y solo entonces sustituir el archivo final si ya existe. Si la verificación o
la escritura fallan, conservar las fuentes y cualquier archivo final anterior,
y comunicar que no se ha generado un cierre nuevo válido.
~~~

#### Definición de transacción

Modo de ejecución única: transaction es null y get_transaction_data es [].

#### INIT

1. Fijar el periodo del cierre entre el 1 y el 31 de octubre de 2026 inclusive y las reglas de importes,
   cambios y presupuestos de la solicitud.

2. Inventariar los CSV de ventas y devoluciones y localizar presupuestos.csv y tipos_cambio.csv sin
   modificar las fuentes.

3. Preparar las rutas de salida cierre_octubre_2026.temporal.xlsx y cierre_octubre_2026.xlsx dentro de
   /datos/cierre_octubre_2026.

4. Preparar las estructuras globales Detalle, Resumen, Control e Incidencias con sus columnas
   solicitadas, sin crear una colección de transacciones.

5. Comprobar permisos de lectura y escritura y registrar las fuentes ausentes o inaccesibles como errores
   bloqueantes.

#### GET_TRANSACTION_DATA

Sin tareas en esta fase.

#### PROCESS_TRANSACTION

1. Leer todos los CSV accesibles usando UTF-8 y punto y coma, conservar archivo y fila de origen y
   registrar las fuentes ilegibles o incompletas.

2. Verificar las columnas obligatorias de cada fuente y contar sus filas; admitir archivos con solo
   encabezados como fuentes vacías válidas.

3. Normalizar identificadores, empresas y monedas, validar fechas e importes y seleccionar octubre de
   2026; contar los registros válidos fuera de periodo y registrar como bloqueantes los campos inválidos
   o ausentes.

4. Asignar VENTA o DEVOLUCION según la carpeta y consolidar duplicados por TipoMovimiento, Empresa y
   MovimientoID; conservar sus orígenes y bloquear las claves con datos contradictorios.

5. Validar la tabla de cambios, consolidar claves exactas con igual tipo y registrar tipos no positivos,
   no finitos, contradictorios o distintos de 1 para EUR como bloqueantes.

6. Seleccionar los presupuestos de octubre, validar sus importes y consolidar duplicados coherentes por
   Periodo y Empresa; registrar los contradictorios como bloqueantes.

7. Comprobar la cobertura de presupuesto de todas las empresas con movimientos y la correspondencia
   exacta de cambios por Fecha, Moneda y Empresa para monedas distintas de EUR; registrar cada ausencia
   sin sustituir datos.

8. Si existen incidencias bloqueantes, omitir los cálculos del cierre y preparar estado BLOQUEADO con
   Detalle y Resumen vacíos; continuar con la construcción y comprobación del libro de incidencias.

9. Si las validaciones permiten continuar, aplicar los signos de ventas y devoluciones, convertir los
   importes a EUR mediante aritmética decimal y redondear cada importe convertido a dos decimales con
   mitades hacia arriba.

10. Construir Detalle con los movimientos únicos, sus importes originales y convertidos, el margen de
    cada movimiento y todas las referencias de origen.

11. Agregar por empresa los importes de Detalle, incorporar las empresas presentes solo en el presupuesto
    y calcular VentasNetasEUR, CosteNetoEUR y MargenEUR.

12. Incorporar los presupuestos y calcular los porcentajes de cumplimiento; dejar vacíos los porcentajes
    cuyo presupuesto sea cero y registrar el aviso correspondiente.

13. Comprobar recuentos y conciliación entre Detalle y Resumen con tolerancia de 0.01 EUR inclusive; si
    falla un control, marcar BLOQUEADO y dejar ambas hojas solo con encabezados.

14. Construir las cuatro hojas solicitadas con estado general COMPLETO o BLOQUEADO, los controles, las
    incidencias y únicamente los resultados permitidos por ese estado.

15. Guardar el libro en /datos/cierre_octubre_2026/cierre_octubre_2026.temporal.xlsx sin alterar las
    fuentes ni el archivo final anterior.

16. Reabrir el libro temporal y verificar hojas, columnas, recuentos, estado general y controles
    aritméticos aplicables antes de aceptarlo como nuevo informe.

17. Sustituir el archivo final únicamente si la verificación es correcta y comunicar su ruta y estado; si
    la escritura o verificación fallan, conservar el archivo anterior e informar de que no hay un cierre
    nuevo válido.

<a id="caso-informe"></a>

### 17.5. Conciliación global de envíos

#### Solicitud completa

~~~text
Realizar una única conciliación global de los envíos expedidos entre el
2026-10-01 y el 2026-10-31 inclusive entre el portal del transportista y el ERP
configurados. Ambos sistemas tienen sesión iniciada y permiten exportar todos
los eventos de los envíos seleccionados a CSV UTF-8 con punto y coma. No crear
transacciones por envío y no modificar registros en ninguno de los sistemas.
Si falta algún dato de conexión imprescindible, solicitarlo antes de acceder.

Usar el IdEjecucion único proporcionado en la configuración. Si falta, solicitarlo
antes de descargar; si su carpeta ya existe, solicitar un identificador nuevo
para no sobrescribir las fuentes de otra ejecución. Guardar los originales en
/datos/conciliacion_envios_octubre_2026/{IdEjecucion}/fuentes/transportista.csv y
/datos/conciliacion_envios_octubre_2026/{IdEjecucion}/fuentes/erp.csv. Conservarlos
sin modificaciones junto al informe final.

Aplicar el periodo a FechaExpedicion, no a ActualizadoEn: se necesita el último
estado disponible al exportar de cada envío expedido en octubre, aunque su
último cambio de estado sea posterior. Para cada sistema, registrar la fecha
y hora de extracción y el total de filas de la exportación mostrado por el
sistema. Exigir la exportación completa, no solo la página visible, y comprobar
que sus filas de datos coinciden con ese total. Si no es posible verificar la
completitud, tratarla como error bloqueante.

Ambos CSV deben tener EnvioID, FechaExpedicion, Estado, ActualizadoEn y CosteEUR.
EnvioID es texto: recortar espacios pero conservar ceros iniciales y respetar
las mayúsculas y minúsculas originales.
FechaExpedicion usa AAAA-MM-DD y ActualizadoEn usa ISO 8601 con desplazamiento
horario explícito; comparar ActualizadoEn tras convertirlo a UTC y mantener
FechaExpedicion como la fecha civil indicada.
CosteEUR es un decimal no negativo y finito, con punto decimal y como máximo
dos decimales; no hay conversiones de moneda. No interpretar vacíos como cero.
Realizar sumas, diferencias y comparaciones de tolerancia mediante aritmética
decimal, sin coma flotante binaria.

Normalizar Estado recortando espacios y convirtiéndolo a mayúsculas. Aplicar
exactamente esta tabla de equivalencias:
- TRANSPORTISTA: CREADO -> PENDIENTE; RECOGIDO -> EN_TRANSITO;
  EN_REPARTO -> EN_TRANSITO; ENTREGADO -> ENTREGADO; ANULADO -> CANCELADO.
- ERP: PENDIENTE -> PENDIENTE; PREPARADO -> PENDIENTE; ENVIADO -> EN_TRANSITO;
  ENTREGADO -> ENTREGADO; CANCELADO -> CANCELADO.
Los estados no incluidos en la tabla son desconocidos; no inferir equivalencias.

Selección y calidad de datos:
1. Una fuente ausente, ilegible, sin columnas obligatorias o sin completitud
   comprobada bloquea toda la conciliación.
2. Filas sin EnvioID se excluyen del cruce y generan incidencia. Si un EnvioID
   tiene alguna FechaExpedicion inválida o algún ActualizadoEn inválido, marcar
   ese envío como NO_VERIFICABLE: no es posible elegir su último evento de forma
   fiable. También es NO_VERIFICABLE si dentro de un sistema el mismo EnvioID
   presenta distintas fechas de expedición. Conservar la referencia de esas filas.
   Los IDs con fecha no verificable se conservan como candidatos de la exportación
   filtrada; no afirmar que su fecha cumple el periodo.
3. Excluir del cruce los envíos cuya fecha válida de expedición esté fuera de
   octubre y registrar el aviso FUERA_PERIODO.
4. Por sistema y EnvioID, elegir el evento con el mayor ActualizadoEn. Si varios
   eventos comparten ese máximo y coinciden FechaExpedicion, Estado normalizado
   y CosteEUR numérico, conservar uno y contar los duplicados. Si difieren,
   registrar conflicto y marcar el envío como NO_VERIFICABLE sin elegir una versión.
5. Si el evento seleccionado tiene un estado desconocido o un CosteEUR inválido
   o ausente, marcar el envío como NO_VERIFICABLE; no reutilizar datos de eventos
   anteriores ni inventar valores. Los campos no verificables quedan vacíos.

Cruzar las dos colecciones completas por EnvioID mediante unión externa completa.
La prioridad del resultado es NO_VERIFICABLE si alguna de sus fuentes es inválida;
después SOLO_TRANSPORTISTA o SOLO_ERP si falta en la otra fuente. Para envíos
comparables presentes en ambas fuentes, calcular tres indicadores: DiferenciaFecha,
DiferenciaEstado y DiferenciaCoste. DiferenciaCosteEUR es el coste del transportista
menos el coste del ERP; marcar DiferenciaCoste solo si su valor absoluto es mayor
que 0.02 EUR. El límite de 0.02 EUR inclusive se considera coincidente. DiferenciaFecha
compara FechaExpedicion y DiferenciaEstado compara los estados canónicos. Usar
resultado CONCILIADO si los tres indicadores son falsos, y DIFERENCIAS en otro caso.
No corregir ningún estado, coste ni fecha en los sistemas de origen.

Generar en la carpeta de IdEjecucion el archivo conciliacion_envios_octubre_2026.xlsx
con cuatro hojas:
- Conciliacion: EnvioID, FechaExpedicionTransportista, FechaExpedicionERP,
  EstadoTransportista, EstadoERP, CosteTransportistaEUR, CosteERPEUR,
  DiferenciaCosteEUR, DiferenciaFecha, DiferenciaEstado, DiferenciaCoste y Resultado.
  Los estados de esta hoja son los canónicos. Para filas no comparables, los
  indicadores y diferencias que no puedan calcularse quedan vacíos.
- Resumen: Resultado, NumeroEnvios, CosteTransportistaEUR y CosteERPEUR. Sumar
  solamente costes válidos disponibles, sin reemplazar ausencias por valores
  supuestos; indicar en Control cuántos costes se han incluido en cada suma.
  Si un grupo no tiene ningún coste válido de una fuente, dejar vacía esa suma
  y registrar cero costes incluidos para esa fuente y grupo.
- Control: Control, Valor y Estado; incluir fechas de extracción, rutas originales,
  totales publicados y descargados, filas inválidas, duplicados eliminados,
  envíos fuera de periodo, IDs únicos de cada fuente, tamaño de la unión,
  comprobaciones de recuentos, incidencias y estado general.
- Incidencias: Severidad, Sistema, EnvioID, Fila, Codigo y Descripcion.
Cada EnvioID identificable que no se haya excluido por fecha válida fuera del
periodo debe aparecer exactamente una vez en Conciliacion, incluso si es
NO_VERIFICABLE. La suma de NumeroEnvios en Resumen
debe coincidir con las filas de Conciliacion y con el tamaño de la unión de IDs.
Los controles de importes entre ambas hojas deben coincidir al céntimo.

Si hay un error bloqueante de fuentes o de controles finales, el estado general
será BLOQUEADO, y Conciliacion y Resumen contendrán solo encabezados. Si hay
incidencias de filas o resultados distintos de CONCILIADO, usar CON_INCIDENCIAS;
en caso contrario, usar COMPLETO. Las exportaciones vacías verificadas son
válidas: producir un informe con cero envíos si ambas fuentes están vacías.
Guardar primero conciliacion_envios_octubre_2026.temporal.xlsx, comprobarlo y
renombrarlo al archivo final solo si la escritura y verificación son correctas.
Si no se consigue guardar o verificar, conservar las fuentes e informar del fallo
sin presentar la conciliación como completada.
~~~

#### Definición de transacción

Modo de ejecución única: transaction es null y get_transaction_data es [].

#### INIT

1. Comprobar la configuración de ambos portales y la existencia de sus sesiones iniciadas; solicitar
   cualquier dato de conexión imprescindible que falte.

2. Obtener IdEjecucion de la configuración y comprobar que su carpeta no existe; solicitar un
   identificador nuevo si falta o ya está utilizado.

3. Crear la carpeta de ejecución y su subcarpeta fuentes dentro de
   /datos/conciliacion_envios_octubre_2026, conservando las ejecuciones anteriores.

4. Fijar el periodo de FechaExpedicion en octubre de 2026, la comparación de ActualizadoEn en UTC y la
   tolerancia de costes de 0.02 EUR inclusive.

5. Preparar las tablas globales, la correspondencia de estados y las cuatro hojas solicitadas, sin crear
   items de trabajo por envío.

#### GET_TRANSACTION_DATA

Sin tareas en esta fase.

#### PROCESS_TRANSACTION

1. Seleccionar en el portal del transportista los envíos expedidos en octubre y descargar la exportación
   completa a fuentes/transportista.csv, registrando el total publicado y la fecha y hora de extracción.

2. Seleccionar en el ERP los envíos expedidos en octubre y descargar la exportación completa a
   fuentes/erp.csv, registrando el total publicado y la fecha y hora de extracción.

3. Comprobar que ambas descargas han terminado, son legibles y contienen las columnas obligatorias;
   verificar sus filas de datos contra los totales publicados y registrar cualquier falta de completitud
   como bloqueante.

4. Si existe un bloqueo de fuentes, omitir los cruces y cálculos y preparar un informe BLOQUEADO con las
   incidencias; continuar directamente con la construcción y comprobación del libro final.

5. Leer las fuentes válidas sin modificarlas, conservar sus filas de origen, normalizar EnvioID como
   texto sin perder ceros iniciales y excluir los IDs vacíos registrando sus incidencias.

6. Validar FechaExpedicion y ActualizadoEn, convertir las horas válidas a UTC y marcar como no
   verificables los IDs con fechas inválidas o fechas de expedición contradictorias; excluir los envíos
   válidos fuera de octubre con su aviso.

7. Agrupar globalmente por sistema y EnvioID y seleccionar el máximo ActualizadoEn; consolidar empates
   coherentes y marcar como no verificables los empates con datos contradictorios.

8. Normalizar y mapear el estado del evento seleccionado usando exclusivamente la tabla de equivalencias
   de la solicitud; registrar los estados desconocidos sin inferir su significado.

9. Validar el CosteEUR del evento seleccionado y marcar como no verificables los envíos con estado
   desconocido o coste ausente, inválido o con más de dos decimales, sin recuperar valores de eventos
   anteriores.

10. Realizar una unión externa completa por EnvioID de las dos colecciones, conservando todos los IDs
    identificables que no se hayan excluido por una fecha válida fuera de octubre, incluidos los no
    verificables.

11. Asignar NO_VERIFICABLE, SOLO_TRANSPORTISTA o SOLO_ERP cuando corresponda y, en los envíos
    comparables, calcular las diferencias de fecha, estado canónico y coste mediante aritmética decimal
    con el límite de 0.02 EUR inclusive.

12. Construir una fila de Conciliacion por EnvioID con resultado CONCILIADO o DIFERENCIAS para los
    comparables y con los demás resultados establecidos; dejar vacíos los indicadores que no puedan
    calcularse.

13. Agrupar la conciliación por Resultado para construir Resumen, sumar solo costes válidos disponibles,
    dejar vacías las sumas sin valores y registrar en Control los recuentos incluidos y las referencias a
    las fuentes.

14. Verificar que el tamaño de la unión coincide con las filas de Conciliacion y la suma de NumeroEnvios,
    y que los totales monetarios coinciden al céntimo; convertir cualquier incumplimiento en bloqueo del
    informe.

15. Construir las cuatro hojas con estado BLOQUEADO, CON_INCIDENCIAS o COMPLETO según las reglas; si hay
    bloqueo, conservar únicamente los encabezados en Conciliacion y Resumen.

16. Guardar el libro en conciliacion_envios_octubre_2026.temporal.xlsx dentro de la carpeta de
    IdEjecucion, manteniendo intactos los CSV originales.

17. Reabrir el archivo temporal y comprobar hojas, columnas, recuentos, totales y correspondencia entre
    el estado general y el contenido permitido.

18. Renombrar el temporal al archivo final únicamente si la comprobación es correcta y comunicar su ruta
    y estado; si falla la escritura o verificación, conservar las fuentes y comunicar el fallo sin dar la
    conciliación por completada.
