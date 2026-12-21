"""Modelos del plan, independientes de LangChain y del ejecutor.

Guardar este módulo como models/plan_structure.py y construir el modelo después
de cargar los agentes: Plan = build_plan_model(registry).

Hay exactamente cinco tipos de tarea: simple, conditional, loop, human y
event_wait. Las responsabilidades agrupan tareas; no son un sexto tipo.

Este módulo valida la estructura, las referencias y los ámbitos del plan.
No ejecuta agentes, no envía notificaciones y no comprueba datos que todavía
deben producir las aplicaciones. Las rutas de datos son JSON Pointer, nunca
expresiones de Python.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Annotated, Any, Literal, Union

import json

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    StringConstraints,
    field_validator,
    model_validator,
)

from models.output_schema import OutputProperty, OutputSchema, OutputType, resolve_schema_pointer


IDENTIFIER_PATTERN = r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$"

Identifier = Annotated[
    StrictStr,
    StringConstraints(pattern=IDENTIFIER_PATTERN),
]
NonBlankString = Annotated[
    StrictStr,
    StringConstraints(min_length=1, pattern=r"\S"),
]
PositiveInteger = Annotated[StrictInt, Field(gt=0)]
FiniteFloat = Annotated[StrictFloat, Field(allow_inf_nan=False)]


def _strict_json_scalar(value: Any) -> Any:
    """Evita convertir Decimal, Enum u otros objetos a escalares JSON."""
    if value is None or type(value) in (str, int, float, bool):
        return value
    raise ValueError(
        "Un escalar JSON debe ser str, int, float, bool o null, "
        "sin conversiones desde otros tipos."
    )


JSONScalar = Annotated[
    Union[StrictStr, StrictInt, FiniteFloat, StrictBool, None],
    BeforeValidator(_strict_json_scalar),
]


class _PlanModel(BaseModel):
    """Base compartida: los campos desconocidos y los números no finitos fallan."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class DataRef(_PlanModel):
    """Referencia a una salida anterior o a un elemento de un bucle activo."""

    source: Literal["task", "item"]
    key: Identifier = Field(
        description="ID de una tarea accesible o alias de un elemento activo."
    )
    path: StrictStr = Field(
        default="",
        description=(
            "JSON Pointer RFC 6901: '' selecciona la raíz; '/campo' o '/0' "
            "seleccionan un valor interior. No admite expresiones ni eval."
        ),
    )

    @field_validator("path")
    @classmethod
    def validate_json_pointer(cls, value: str) -> str:
        if value == "":
            return value
        if not value.startswith("/"):
            raise ValueError(
                "Un JSON Pointer debe ser '' o empezar por '/'; "
                "no se admite el formato de fragmento '#/...'."
            )
        if re.search(r"~(?![01])", value):
            raise ValueError(
                "Escape JSON Pointer inválido: '~' debe escribirse '~0' "
                "y una barra dentro de una clave debe escribirse '~1'."
            )
        return value


class InputBinding(_PlanModel):
    """Da un nombre local a un dato que recibirá una tarea."""

    name: Identifier
    source: DataRef


class Predicate(_PlanModel):
    """Comparación declarativa; sus valores reales se comprobarán al ejecutar."""

    left: DataRef
    operator: Literal[
        "eq", "ne", "lt", "lte", "gt", "gte", "is_empty", "is_not_empty"
    ]
    right: Union[JSONScalar, DataRef] = None

    @model_validator(mode="after")
    def validate_operand(self):
        if self.operator in {"is_empty", "is_not_empty"}:
            if self.right is not None:
                raise ValueError(
                    f"El operador {self.operator!r} es unario y exige right=null."
                )
        elif self.operator in {"lt", "lte", "gt", "gte"}:
            if not isinstance(self.right, DataRef) and type(self.right) not in (
                int,
                float,
            ):
                raise ValueError(
                    f"El operador {self.operator!r} exige un literal numérico "
                    "o una DataRef; un booleano no cuenta como número."
                )
        return self


class Condition(_PlanModel):
    """Combina predicados mediante todos (all) o alguno (any)."""

    mode: Literal["all", "any"] = "all"
    predicates: list[Predicate] = Field(min_length=1)


class EventCorrelation(_PlanModel):
    """Relaciona una clave literal del evento con un dato ya disponible."""

    field: NonBlankString = Field(
        description=(
            "Nombre literal de un campo de primer nivel del evento. "
            "No es una ruta ni una expresión."
        )
    )
    value: DataRef


class Responsibility(_PlanModel):
    """Agrupación organizativa: no modifica el orden de ejecución de las tareas."""

    id: Identifier
    objective: NonBlankString
    task_ids: list[Identifier] = Field(
        min_length=1,
        description=(
            "Raíces seleccionadas de una misma secuencia léxica. Seleccionar "
            "un control incluye todas sus tareas descendientes."
        ),
    )
    children: list[Responsibility] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def reserve_root(cls, value: str) -> str:
        if value == "root":
            raise ValueError(
                "'root' está reservado para el ámbito general del plan."
            )
        return value

    @field_validator("task_ids")
    @classmethod
    def unique_task_ids(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError(
                "Una responsabilidad no puede repetir IDs en task_ids."
            )
        return value


class _TaskBase(_PlanModel):
    """Datos comunes a los cinco tipos de tarea."""

    kind: str
    id: Identifier = Field(
        description="ID snake_case único en todo el árbol de tareas."
    )
    title: NonBlankString
    instructions: NonBlankString
    expected_results: NonBlankString = Field(
        description=(
            "Resultado observable y formato esperado. Es un criterio para el "
            "ejecutor; este modelo no verifica que el resultado ya exista."
        )
    )
    inputs: list[InputBinding] = Field(default_factory=list)

    @field_validator("inputs")
    @classmethod
    def unique_input_names(
        cls, value: list[InputBinding]
    ) -> list[InputBinding]:
        names = [binding.name for binding in value]
        if len(names) != len(set(names)):
            raise ValueError("Los nombres de inputs deben ser únicos por tarea.")
        return value


class _OutputTask(_TaskBase):
    """Contrato opcional para conservar la lectura de planes anteriores."""

    output_type: OutputType = "object"
    output_schema: OutputSchema | None = Field(
        default=None,
        description=(
            "Contrato preciso de salida. Todas sus propiedades son obligatorias; "
            "nullable permite null en campos o elementos. Los nuevos planes "
            "deben declararlo, incluyendo las claves usadas por DataRef."
        ),
    )

    @model_validator(mode="after")
    def validate_output_contract(self):
        if self.output_schema is not None:
            if self.output_schema.type != self.output_type:
                raise ValueError("output_schema.type debe coincidir con output_type.")
            if self.output_schema.nullable and self.output_type != "null":
                raise ValueError("La raíz de output_schema no puede ser nullable: output_type exige un tipo concreto.")
        return self


def _child_sequences(
    task: _TaskBase,
) -> Iterator[tuple[str, list[_TaskBase]]]:
    """Enumera secuencias hijas; mantiene separadas adquisición, cuerpo y ramas."""
    if task.kind == "loop":
        yield "get_transactions", task.get_transactions
        yield "body", task.body
    elif task.kind == "conditional":
        for index, case in enumerate(task.cases):
            yield f"cases[{index}].tasks", case.tasks
        if task.default_case is not None:
            yield "default_case.tasks", task.default_case.tasks


def iter_tasks(tasks: Iterable[_TaskBase]) -> Iterator[_TaskBase]:
    """Recorre todas las tareas en profundidad, incluidas todas las ramas.

    Es un recorrido de la definición para inspeccionar o visualizar el plan.
    No decide qué rama ocurrirá ni expande las iteraciones de un bucle.
    """
    for task in tasks:
        yield task
        for _, children in _child_sequences(task):
            yield from iter_tasks(children)


@dataclass(frozen=True)
class _TaskInfo:
    task: _TaskBase
    sequence: tuple[str, ...]
    order: int
    covered_ids: frozenset[str]


def _index_tasks(tasks: list[_TaskBase]) -> dict[str, _TaskInfo]:
    """Indexa IDs, secuencias léxicas y cobertura de cada control."""
    index: dict[str, _TaskInfo] = {}

    def visit(
        sequence_tasks: list[_TaskBase], sequence: tuple[str, ...]
    ) -> set[str]:
        covered: set[str] = set()
        for task in sequence_tasks:
            if task.id in index:
                raise ValueError(
                    f"ID de tarea repetido en el plan: {task.id!r}."
                )
            order = len(index)
            # Reservar el ID antes de descender permite detectar repeticiones.
            index[task.id] = _TaskInfo(
                task, sequence, order, frozenset({task.id})
            )
            subtree = {task.id}
            for label, children in _child_sequences(task):
                subtree.update(
                    visit(children, (*sequence, task.id, label))
                )
            index[task.id] = _TaskInfo(
                task, sequence, order, frozenset(subtree)
            )
            covered.update(subtree)
        return covered

    visit(tasks, ("tasks",))
    return index


_SchemaChoices = tuple[OutputSchema | None, ...]


def _validate_ref(
    ref: DataRef,
    available: Mapping[str, _TaskBase],
    aliases: Mapping[str, _SchemaChoices],
    location: str,
    schemas: Mapping[str, _SchemaChoices],
) -> _SchemaChoices:
    if ref.source == "task":
        if ref.key not in available:
            raise ValueError(
                f"{location}: la tarea {ref.key!r} todavía no está disponible "
                "o pertenece a otro ámbito."
            )
    elif ref.key not in aliases:
        raise ValueError(
            f"{location}: el alias de elemento {ref.key!r} no está activo."
        )
    choices = schemas.get(ref.key, (None,)) if ref.source == "task" else aliases[ref.key]
    resolved: list[OutputSchema | None] = []
    for schema in choices:
        try:
            resolved.append(resolve_schema_pointer(schema, ref.path) if schema is not None else None)
        except ValueError as exc:
            hint = ""
            if len(choices) > 1:
                # Resultado de un control con varias ramas: cada rama exporta su
                # propia forma y la ruta tiene que existir en todas.
                hint = (" Esta referencia lee el resultado de un control con varias ramas; la ruta "
                        "debe existir en el resultado de TODAS sus ramas. Lee el dato dentro de la "
                        "rama que lo produce, o haz que todas las ramas exporten un result con esa "
                        "propiedad.")
            raise ValueError(f"{location}: referencia {ref.key!r} con ruta {ref.path!r}: {exc}{hint}") from exc
    return tuple(resolved)


def _validate_condition(
    condition: Condition,
    available: Mapping[str, _TaskBase],
    aliases: Mapping[str, _SchemaChoices],
    location: str,
    schemas: Mapping[str, _SchemaChoices],
) -> None:
    for index, predicate in enumerate(condition.predicates):
        prefix = f"{location}.predicates[{index}]"
        _validate_ref(predicate.left, available, aliases, f"{prefix}.left", schemas)
        if isinstance(predicate.right, DataRef):
            _validate_ref(
                predicate.right, available, aliases, f"{prefix}.right", schemas
            )


def _output_type(task: _TaskBase) -> str:
    # Los condicionales y los bucles devuelven objetos de resultado/resumen.
    return getattr(task, "output_type", "object")


def _conditional_schemas(branches: list[tuple[Any, bool, _SchemaChoices, bool]]) -> _SchemaChoices:
    """Describe /value por rama cuando al menos un resultado tiene contrato."""
    if not any(has_result and any(schema is not None for schema in choices)
               for _, _, choices, has_result in branches):
        return (None,)
    choices: list[OutputSchema | None] = []
    scalar_types = {str: "string", bool: "boolean", int: "integer", float: "number", type(None): "null"}
    for case, is_default, values, _ in branches:
        for value_schema in values:
            if value_schema is None:
                choices.append(None)
                continue
            choices.append(OutputSchema(type="object", properties=[
                OutputProperty(name="case", schema=OutputSchema(type=scalar_types[type(case)])),
                OutputProperty(name="is_default", schema=OutputSchema(type="boolean")),
                OutputProperty(name="value", schema=value_schema),
            ]))
    return tuple(choices)


def _validate_sequence(
    tasks: list[_TaskBase],
    inherited: Mapping[str, _TaskBase],
    aliases: Mapping[str, _SchemaChoices],
    location: str,
    inherited_schemas: Mapping[str, _SchemaChoices] | None = None,
) -> tuple[dict[str, _TaskBase], dict[str, _SchemaChoices]]:
    """Simula únicamente la visibilidad de datos, nunca la ejecución."""
    available = dict(inherited)
    schemas = dict(inherited_schemas or {})

    for task in tasks:
        current = f"{location}/{task.id}"

        # Los inputs se resuelven al entrar: la salida propia aún no existe.
        for binding in task.inputs:
            _validate_ref(
                binding.source,
                available,
                aliases,
                f"{current}.inputs[{binding.name}]",
                schemas,
            )

        task_schemas: _SchemaChoices = (getattr(task, "output_schema", None),)
        if task.kind == "conditional":
            branches: list[tuple[Any, bool, _SchemaChoices, bool]] = []
            if task.condition is not None:
                _validate_condition(
                    task.condition, available, aliases, f"{current}.condition", schemas
                )
            if task.selector is not None:
                _validate_ref(
                    task.selector, available, aliases, f"{current}.selector", schemas
                )
            for branch_index, branch in enumerate(task.cases):
                branch_location = f"{current}.cases[{branch_index}]"
                branch_available, branch_schemas = _validate_sequence(
                    branch.tasks, available, aliases, branch_location, schemas
                )
                result_schemas = (OutputSchema(type="null"),)
                if branch.result is not None:
                    result_schemas = _validate_ref(
                        branch.result,
                        branch_available,
                        aliases,
                        f"{branch_location}.result",
                        branch_schemas,
                    )
                branches.append((branch.value, False, result_schemas, branch.result is not None))
            if task.default_case is not None:
                branch = task.default_case
                branch_available, branch_schemas = _validate_sequence(
                    branch.tasks,
                    available,
                    aliases,
                    f"{current}.default_case",
                    schemas,
                )
                result_schemas = (OutputSchema(type="null"),)
                if branch.result is not None:
                    result_schemas = _validate_ref(
                        branch.result,
                        branch_available,
                        aliases,
                        f"{current}.default_case.result",
                        branch_schemas,
                    )
                branches.append((None, True, result_schemas, branch.result is not None))
            task_schemas = _conditional_schemas(branches)
            # Cada rama es privada. Fuera aparecerá solo el ID del condicional.

        elif task.kind == "loop":
            if task.item_name in aliases:
                raise ValueError(
                    f"{current}: el alias {task.item_name!r} ocultaría "
                    "un elemento de un bucle exterior."
                )

            # La adquisición no conoce todavía el nuevo elemento del bucle.
            acquired, acquired_schemas = _validate_sequence(
                task.get_transactions,
                available,
                aliases,
                f"{current}.get_transactions",
                schemas,
            )
            collection_schemas = _validate_ref(
                task.collection, acquired, aliases, f"{current}.collection", acquired_schemas
            )
            if (
                task.collection.source == "task"
                and task.collection.path == ""
                and _output_type(acquired[task.collection.key]) != "array"
            ):
                raise ValueError(
                    f"{current}.collection: la salida raíz de "
                    f"{task.collection.key!r} debe declarar output_type='array'. "
                    "Una ruta interior o un elemento se validarán al ejecutar."
                )
            for schema in collection_schemas:
                if schema is not None and (schema.type != "array" or schema.nullable):
                    raise ValueError(f"{current}.collection: output_schema debe garantizar un array no nullable.")

            _validate_sequence(
                task.body,
                acquired,
                {**aliases, task.item_name: tuple(schema.items if schema is not None else None
                                                  for schema in collection_schemas)},
                f"{current}.body",
                acquired_schemas,
            )
            # La adquisición permanece en este ámbito; el cuerpo no escapa.
            available = acquired
            schemas = acquired_schemas

        elif task.kind == "event_wait":
            for correlation_index, correlation in enumerate(task.correlation):
                _validate_ref(
                    correlation.value,
                    available,
                    aliases,
                    f"{current}.correlation[{correlation_index}].value",
                    schemas,
                )

        available[task.id] = task
        schemas[task.id] = task_schemas

    return available, schemas


def _validate_responsibilities(
    responsibilities: list[Responsibility],
    index: Mapping[str, _TaskInfo],
) -> None:
    seen_ids: set[str] = set()

    def visit(
        groups: list[Responsibility],
        parent_coverage: frozenset[str] | None,
    ) -> None:
        sibling_coverage: set[str] = set()
        for group in groups:
            if group.id in seen_ids:
                raise ValueError(
                    f"ID de responsabilidad repetido: {group.id!r}."
                )
            seen_ids.add(group.id)

            unknown = [key for key in group.task_ids if key not in index]
            if unknown:
                raise ValueError(
                    f"Responsabilidad {group.id!r}: IDs de tarea "
                    f"desconocidos: {unknown}."
                )
            sequences = {index[key].sequence for key in group.task_ids}
            if len(sequences) != 1:
                raise ValueError(
                    f"Responsabilidad {group.id!r}: sus task_ids deben "
                    "pertenecer a una misma secuencia léxica."
                )
            coverage = frozenset().union(
                *(index[key].covered_ids for key in group.task_ids)
            )
            if parent_coverage is not None and not coverage < parent_coverage:
                raise ValueError(
                    f"Responsabilidad {group.id!r}: un hijo debe estar "
                    "estrictamente contenido en su padre, sin igualarlo."
                )
            overlap = sibling_coverage.intersection(coverage)
            if overlap:
                raise ValueError(
                    f"Responsabilidad {group.id!r}: solapa con un grupo "
                    f"hermano en las tareas {sorted(overlap)}."
                )
            sibling_coverage.update(coverage)
            visit(group.children, coverage)

    # Los grupos de primer nivel pueden cubrir todo el plan. La contención
    # estricta se aplica a los hijos explícitos de una responsabilidad.
    visit(responsibilities, None)


def _validate_complete_plan(plan: BaseModel) -> dict[str, _TaskInfo]:
    if bool(plan.tasks) == bool(plan.blockers):
        raise ValueError(
            "El plan debe contener tareas o bloqueos: no ambos ni ambos vacíos."
        )
    if plan.blockers and plan.responsibilities:
        raise ValueError(
            "Un plan bloqueado no puede contener responsabilidades."
        )

    index = _index_tasks(plan.tasks)
    _validate_sequence(plan.tasks, {}, {}, "plan")
    _validate_responsibilities(plan.responsibilities, index)
    return index


def _supervision_specs(plan: BaseModel) -> list[dict[str, Any]]:
    """Deriva ámbitos de supervisión sin crear ni invocar agentes."""
    index = _validate_complete_plan(plan)

    def make_spec(
        scope_id: str,
        parent_scope_id: str | None,
        objective: str,
        task_ids: list[str],
    ) -> dict[str, Any]:
        ordered_roots = sorted(task_ids, key=lambda key: index[key].order)
        coverage: set[str] = set()
        for key in ordered_roots:
            coverage.update(index[key].covered_ids)

        agent_ids: list[str] = []
        for key, info in index.items():
            if key in coverage and info.task.kind == "simple":
                agent_id = info.task.agent.value
                if agent_id not in agent_ids:
                    agent_ids.append(agent_id)

        return {
            "scope_id": scope_id,
            "parent_scope_id": parent_scope_id,
            "objective": objective,
            "task_ids": ordered_roots,
            "agent_ids": agent_ids,
            "requires_supervisor": len(agent_ids) > 1,
        }

    specs = [
        make_spec(
            "root", None, plan.objective, [task.id for task in plan.tasks]
        )
    ]

    def visit(groups: list[Responsibility], parent_scope_id: str) -> None:
        for group in groups:
            specs.append(
                make_spec(
                    group.id,
                    parent_scope_id,
                    group.objective,
                    group.task_ids,
                )
            )
            visit(group.children, group.id)

    visit(plan.responsibilities, "root")
    return specs


def _scalar_identity(value: Any) -> tuple[Any, ...]:
    """Iguala 1 y 1.0, pero mantiene separados True, 1 y '1'."""
    if value is None:
        return ("null",)
    if type(value) is bool:
        return ("boolean", value)
    if type(value) in (int, float):
        return ("number", value)
    return ("string", value)


def _registry_agent_ids(registry: Any) -> list[str]:
    getter = getattr(registry, "get_catalog", None)
    if not callable(getter):
        raise TypeError("registry debe ofrecer el método get_catalog().")

    catalog = getter()
    if isinstance(catalog, (str, bytes, Mapping)) or not isinstance(
        catalog, Iterable
    ):
        raise TypeError("get_catalog() debe devolver una colección de fichas.")

    agent_ids: list[str] = []
    for position, entry in enumerate(catalog):
        if not isinstance(entry, Mapping):
            raise TypeError(f"La ficha {position} del catálogo no es un objeto.")
        agent_id = entry.get("agent_id")
        if type(agent_id) is not str or not agent_id.strip():
            raise ValueError(
                f"La ficha {position} necesita un agent_id de texto no vacío."
            )
        if agent_id in agent_ids:
            raise ValueError(f"agent_id duplicado en el catálogo: {agent_id!r}.")
        agent_ids.append(agent_id)

    if not agent_ids:
        raise ValueError(
            "Registra al menos un agente antes de construir el modelo Plan."
        )
    return agent_ids


# Validadores de instructions por agente (p. ej. el agente determinista
# "transform", cuyas instructions son un programa JSON). Un error aquí vuelve al
# planificador como error de validación, antes de ejecutar nada.
INSTRUCTION_VALIDATORS: dict[str, Any] = {}


def register_instruction_validator(agent_id: str, validator: Any) -> None:
    """validator(task) lanza ValueError si las instructions no son ejecutables."""
    INSTRUCTION_VALIDATORS[agent_id] = validator


_CALCULATION = re.compile(
    r"(?<!no )(?<!ni )(?<!sin )\b(calcul(?:a|ar|ando|e|en)|agrup(?:a|ar|ando)|promedi(?:a|ar|ando)|"
    r"extrapol(?:a|ar|ando)|sum(?:a|ar|ando)\s+(?:los|las|todos|todas)|calculate|compute|average\s+the|"
    r"group\s+by)\b", re.IGNORECASE)


def _no_calculations_in_office_agent(task: Any) -> None:
    """Regla determinista: los cálculos de tabla se hacen en transform, no con un agente con modelo.

    Un agente de Excel con IA que agrupa o promedia puede dejar celdas vacías y dar el paso por bueno.
    """
    text = str(getattr(task, "instructions", "") or "")
    match = _CALCULATION.search(text)
    if match:
        raise ValueError(
            f"las instrucciones piden calcular ({match.group(0)!r}). Haz los cálculos (precios derivados, "
            "medias, sumas, agrupaciones, extrapolaciones) en una tarea transform con ops de tabla "
            "(collect, cast, compute, group, pivot) y pasa a esta tarea las tablas ya calculadas para que "
            "solo las escriba, sin la palabra calcular ni agrupar en sus instrucciones.")


_CREATE_FILE = re.compile(
    r"\b(gener|cre|guard|redact|escrib|export|produc|rellen|generate|create|save|write|export|produce)\w*\b"
    r"[^.;\n]{0,120}?(?:\.(?:docx?|pdf|html?)\b|\b(?:informe|documento|report|document)\s+(?:en\s+|as\s+)?"
    r"(?:word|pdf|html)\b)", re.IGNORECASE)


def _document_agent_only_reads(task: Any) -> None:
    """Regla determinista: el agente document solo LEE (OCR, inspección, extracción de campos).

    Crear un Word, PDF o HTML es de transform con op render_document; si se encarga a document,
    el paso falla en ejecución porque no tiene herramientas de escritura.
    """
    text = str(getattr(task, "instructions", "") or "")
    match = _CREATE_FILE.search(text)
    if match:
        raise ValueError(
            f"las instrucciones piden crear un documento ({match.group(0)[:80]!r}), pero el agente document solo "
            "lee documentos (OCR, inspección y extracción de campos) y no crea archivos. Genera Word/PDF/HTML "
            "en una tarea transform con op render_document y pásale como inputs TODOS los datos que el "
            "documento debe mostrar (cifras del resumen, tablas).")


def _validate_agent_instructions(tasks: Any) -> None:
    errors = []
    for task in iter_tasks(tasks):
        if task.kind != "simple":
            continue
        agent_id = getattr(task.agent, "value", task.agent)
        validator = INSTRUCTION_VALIDATORS.get(agent_id)
        if validator is None:
            continue
        try:
            validator(task)
        except Exception as exc:  # un validador nunca debe tumbar la planificación
            errors.append(f"{task.id} (agent={agent_id}): {exc if isinstance(exc, ValueError) else f'{type(exc).__name__}: {exc}'}")
    if errors:
        raise ValueError("Instructions no ejecutables: " + " | ".join(errors))


_URL_WORD = re.compile(r"\burl", re.IGNORECASE)
_URL_PARAMS = re.compile(r"\b[a-z][a-z0-9_]{1,30}=(?!(?:true|false|null)\b)(?:\{|\w)|\bpar[aá]metros?\b|\bquery\s*(?:string|params?)\b",
                         re.IGNORECASE)


def _url_param_columns(tasks: Any) -> set[str]:
    """Columnas que el plan construye con transform url_params (URLs con parámetros ya preparadas)."""
    columns = set()
    for task in iter_tasks(tasks):
        if task.kind != "simple" or getattr(task.agent, "value", task.agent) != "transform":
            continue
        try:
            program = json.loads(task.instructions)
        except (TypeError, ValueError):
            continue
        for operation in program.get("operations") or [] if isinstance(program, dict) else []:
            if operation.get("op_type") == "url_params" and isinstance(operation.get("column"), str):
                columns.add(operation["column"])
    return columns


def _browser_reads_by_url_in_loop(tasks: Any, depth: int = 0, built_urls: set[str] | None = None) -> list[str]:
    if built_urls is None:
        built_urls = _url_param_columns(tasks)
    found = []
    for task in tasks:
        if task.kind == "simple" and depth > 0 and getattr(task.agent, "value", task.agent) == "browser":
            text = str(task.instructions or "")
            uses_built = any(re.search(rf"(?<!no )(?<!ni )(?<!sin )\b{re.escape(column)}\b", text, re.IGNORECASE)
                             for column in built_urls)
            if uses_built or (_URL_WORD.search(text) and _URL_PARAMS.search(text)):
                found.append(task.id)
        if task.kind == "simple" and depth > 0 and getattr(task.agent, "value", task.agent) == "scraper":
            found.append(f"{task.id} (scraper dentro de un loop: scraper recibe todas las URLs de una vez "
                         "con urls_from y va fuera del loop, una sola tarea por pasada)")
        for name, children in _child_sequences(task):
            found += _browser_reads_by_url_in_loop(children, depth + (name == "body"), built_urls)
    return found


def _validate_bulk_reads_use_scraper(tasks: Any, agent_ids: list[str]) -> None:
    """Regla determinista: leer muchas páginas que se piden por URL con parámetros es trabajo de scraper.

    Un loop de browser (un agente con modelo leyendo cada página) es lento, caro y deja filas sin
    leer en tablas largas; scraper lee todas las páginas con una receta fija.
    """
    if "scraper" not in agent_ids:
        return
    offending = _browser_reads_by_url_in_loop(tasks)
    if offending:
        raise ValueError(
            f"{', '.join(offending)}: lecturas dentro de un loop de páginas que se piden por URL con "
            "parámetros. Esas lecturas van en scraper, sin loop: una tarea transform construye la tabla de "
            "URLs (date_series, join how=cross, compute url_params) y la escribe en un archivo; una SimpleTask "
            "de scraper la lee con urls_from (path, field y carry con las columnas de contexto) y page_rows; "
            "si hay que repetir consultas que salen vacías con parámetros más finos, otra transform prepara "
            "esas URLs y una segunda pasada de scraper las lee. Los datos generales de cada página (nombre, "
            "puntuaciones) se extraen en esa misma lectura. browser solo para interacciones que no se reflejan "
            "en la URL (login, formularios), antes del scraper.")


def _schema_at(schema: Any, parts: list[str]) -> tuple[Any, str | None]:
    """Sigue un puntero por un output_schema; devuelve (esquema, parte que no existe) sin exigir nada
    cuando el esquema no declara propiedades (contenido libre)."""
    for part in parts:
        if schema is None:
            return None, None
        if getattr(schema, "type", None) == "array":
            if part.isdigit():
                schema = getattr(schema, "items", None)
                continue
            return None, None
        properties = getattr(schema, "properties", None) or []
        if not properties:
            return None, None
        match = next((prop for prop in properties if prop.name == part), None)
        if match is None:
            return None, f"{part} (existen: {', '.join(prop.name for prop in properties)})"
        schema = match.value_schema
    return schema, None


_PAGE_STATUS = {"ok", "empty", "error"}


def _validate_page_status_values(tasks: Any) -> None:
    """Regla determinista: page_status (filas por página de scraper) solo vale ok, empty o error."""
    if not any(task.kind == "simple" and getattr(task.agent, "value", task.agent) == "scraper"
               for task in iter_tasks(tasks)):
        return
    wrong = []

    def visit(node: Any, owner: str) -> None:
        if isinstance(node, dict):
            if node.get("column") == "page_status" or node.get("path") in ("/page_status",):
                value = node.get("value", node.get("equals", node.get("not_equals", node.get("in"))))
                values = value if isinstance(value, list) else [value]
                bad = [v for v in values if isinstance(v, str) and v not in _PAGE_STATUS]
                if bad:
                    wrong.append(f"{owner}: {bad}")
            for item in node.values():
                visit(item, owner)
        elif isinstance(node, list):
            for item in node:
                visit(item, owner)
    for task in iter_tasks(tasks):
        if task.kind == "simple" and getattr(task.agent, "value", task.agent) == "transform":
            try:
                visit(json.loads(task.instructions), task.id)
            except (TypeError, ValueError):
                continue
    if wrong:
        raise ValueError("page_status de scraper solo vale 'ok', 'empty' o 'error'; corrige los filtros: "
                         + " | ".join(wrong))


def _record_columns(schema: Any) -> list[str] | None:
    """Columnas de una tabla según su output_schema: array de objetos, u objeto con records."""
    if schema is None:
        return None
    if getattr(schema, "type", None) == "object":
        records = next((prop for prop in getattr(schema, "properties", None) or [] if prop.name == "records"), None)
        schema = records.value_schema if records is not None else None
    if schema is None or getattr(schema, "type", None) != "array":
        return None
    items = getattr(schema, "items", None)
    properties = getattr(items, "properties", None) or []
    return [prop.name for prop in properties] or None


def _table_columns(node: Any, ops: dict, inputs: dict, seen: set | None = None) -> list[str] | None:
    """Columnas que produce una operación de tabla, cuando se pueden saber sin ejecutarla."""
    seen = seen or set()
    if isinstance(node, dict) and "$op" in node and not node.get("path"):
        name = node["$op"]
        if name in seen or name not in ops:
            return None
        return _op_columns(ops[name], ops, inputs, seen | {name})
    if isinstance(node, dict) and "$input" in node:
        return inputs.get((node["$input"], node.get("path") or ""))
    return None


def _op_columns(op: dict, ops: dict, inputs: dict, seen: set) -> list[str] | None:
    kind = op.get("op")
    base = lambda key="from": _table_columns(op.get(key), ops, inputs, seen)  # noqa: E731
    if kind == "read_table":
        path = op.get("path")
        return inputs.get((path["$input"], "#file")) if isinstance(path, dict) and "$input" in path else None
    if kind in ("filter", "sort", "limit", "dedupe", "cast", "fill_nulls"):
        return base()
    if kind == "compute":
        columns = base()
        return None if columns is None else [*columns, *([op["column"]] if op.get("column") not in columns else [])]
    if kind == "select":
        return list(op.get("columns") or []) or None
    if kind == "rename":
        columns, mapping = base(), op.get("columns") or {}
        return None if columns is None or not isinstance(mapping, dict) else [mapping.get(c, c) for c in columns]
    if kind == "group":
        aggregations = op.get("aggregations")
        return [*(op.get("by") or []), *aggregations] if isinstance(aggregations, dict) else None
    if kind == "concat":
        parts = [_table_columns(table, ops, inputs, seen) for table in op.get("tables") or []]
        if op.get("strict", True) and any(part is not None for part in parts):
            # strict: todas las tablas tienen las mismas columnas; basta con conocer una.
            return next(part for part in parts if part is not None)
        if not parts or any(part is None for part in parts):
            return None
        merged: list[str] = []
        for part in parts:
            merged += [column for column in part if column not in merged]
        return merged
    if kind == "join":
        left, right = base("left"), base("right")
        if left is None or right is None:
            return None
        if op.get("how") in ("anti", "semi"):
            return list(left)
        suffixes = op.get("suffixes") or ["", "_right"]
        if not (isinstance(suffixes, list) and len(suffixes) == 2):
            return None
        left_suffix, right_suffix = str(suffixes[0] or ""), str(suffixes[1] or "")
        shared = set(left) & set(right)
        # Como tables.join: si ya existen columnas con el sufijo, usa _right2, _right3…
        taken, base_suffix, n = set(left) | set(right), right_suffix, 1
        while right_suffix and any(f"{c}{right_suffix}" in taken for c in shared):
            n += 1
            right_suffix = f"{base_suffix}{n}"
        on = op.get("on")
        on_keys = set([on] if isinstance(on, str) else on or []) if op.get("how") != "cross" else set()
        out = []
        for column in left:
            if column in shared and not (column in on_keys and not left_suffix):
                out.append(f"{column}{left_suffix}")
            else:
                out.append(column)
        for column in right:
            if column in shared:
                if column in on_keys and not left_suffix:
                    continue
                out.append(f"{column}{right_suffix}")
            else:
                out.append(column)
        return out
    return None


def _validate_transform_table_outputs(tasks: Any) -> None:
    """Regla determinista: las columnas que el output_schema declara para una tabla salen del
    programa. Si el contrato pide una columna que ninguna operación produce, el paso fallaría
    siempre al ejecutar (y una tabla no tiene respaldo con modelo)."""
    index = {task.id: task for task in iter_tasks(tasks)}
    errors = []
    for task in index.values():
        if task.kind != "simple" or getattr(task.agent, "value", task.agent) != "transform":
            continue
        try:
            program = json.loads(task.instructions)
        except (TypeError, ValueError):
            continue
        if not isinstance(program, dict):
            continue
        ops = {op.get("name"): op for op in program.get("operations") or [] if isinstance(op, dict)}
        inputs = {}
        for binding in task.inputs or []:
            ref = binding.source
            origin = index.get(getattr(ref, "key", None)) if getattr(ref, "source", None) == "task" else None
            scraper = _scraper_origin(ref, index)
            declared = _scraper_declared_columns(scraper) if scraper is not None else None
            if declared:
                inputs[(binding.name, "#file")] = declared
            if origin is None:
                continue
            parts = [part for part in (ref.path or "").split("/") if part]
            found, missing = _schema_at(getattr(origin, "output_schema", None), parts)
            columns = None if missing else _record_columns(found)
            if columns:
                inputs[(binding.name, "")] = columns
                inputs[(binding.name, "/records")] = columns
        for name, op in ops.items():
            # Una operación que lee por nombre columnas que su tabla de entrada no tiene falla
            # siempre (p. ej. select de una columna que un group anterior ya no conserva).
            keys = ("left", "right") if op.get("op") == "join" else ("from",)
            if op.get("op") not in ("select", "filter", "group", "compute", "cast", "dedupe", "sort",
                                    "write_table", "rename"):
                continue
            available = _table_columns(op.get(keys[0]), ops, inputs, {name})
            if available is None:
                continue
            absent = [c for c in _referenced_columns(op) if c not in available]
            if op.get("op") == "select" and isinstance(op.get("columns"), list):
                # select tolera el mismo nombre con las palabras en otro orden
                absent = [c for c in absent if not any(
                    sorted(c.split("_")) == sorted(a.split("_")) and len(c.split("_")) > 1 for a in available)]
            if absent:
                errors.append(f"{task.id}.{name} ({op.get('op')}) usa {absent}, que su tabla de entrada no tiene "
                              f"(columnas: {', '.join(available)})")
        schema = getattr(task, "output_schema", None)
        for prop in getattr(schema, "properties", None) or []:
            op = ops.get(prop.name)
            declared = _record_columns(prop.value_schema)
            if op is None or not declared:
                continue
            produced = _op_columns(op, ops, inputs, {prop.name})
            if produced is None:
                continue
            absent = [column for column in declared if column not in produced]
            if absent:
                errors.append(f"{task.id}.{prop.name}: declara {absent}, pero el programa produce {produced}")
    if errors:
        raise ValueError("transform con columnas que el programa no tiene en ese punto (añade la operación "
                         "que las crea o conserva, p. ej. inclúyelas en el by del group, rename o compute, o "
                         "quítalas): "
                         + " | ".join(errors))


_EXPORT_COLUMNS = re.compile(r"columnas(?:\s+\w+){0,3}?\s*[:(]?\s*\b([A-Za-z_][\w]*(?:\s*,\s*[A-Za-z_][\w]*){2,})",
                             re.I)


_OUTPUT_BINDING = re.compile(r"out|salida|result|destino|export", re.I)


def _scraper_origin(ref, index: dict):
    """Tarea scraper que escribe el archivo al que apunta una referencia: la propia tarea fuente,
    o la scraper que recibe esa misma ruta como destino de su exportación."""
    if getattr(ref, "source", None) != "task":
        return None
    origin = index.get(getattr(ref, "key", None))
    if origin is not None and getattr(origin.agent, "value", origin.agent) == "scraper":
        return origin
    for task in index.values():
        if getattr(task, "kind", None) != "simple" or getattr(task.agent, "value", task.agent) != "scraper":
            continue
        for binding in task.inputs or []:
            other = binding.source
            if (_OUTPUT_BINDING.search(binding.name or "") and getattr(other, "source", None) == "task"
                    and other.key == ref.key and (other.path or "") == (ref.path or "")):
                return task
    return None


def _scraper_declared_columns(task) -> list[str] | None:
    """Columnas que una tarea scraper fija para su CSV ("Columnas exactas: a, b, c")."""
    if getattr(task.agent, "value", task.agent) != "scraper":
        return None
    match = _EXPORT_COLUMNS.search(task.instructions or "")
    return [c.strip() for c in match.group(1).split(",")] if match else None


def _referenced_columns(op: dict, outputs: bool = True) -> list[str]:
    """Columnas de la tabla de entrada que una operación lee por nombre."""
    kind, names = op.get("op"), []
    if kind == "select":
        names += list(op["columns"].values()) if isinstance(op.get("columns"), dict) else list(op.get("columns") or [])
    if kind == "filter":
        names += [w.get("column") for w in op.get("where") or [] if isinstance(w, dict)]
    if kind == "group":
        names += list(op.get("by") or [])
        names += [a.get("column") for a in (op.get("aggregations") or {}).values() if isinstance(a, dict)]
    if kind in ("compute",):
        names += list(op.get("columns") or [])
    if kind == "cast":
        names += list(op.get("columns") or {})
    if kind == "dedupe":
        names += list(op.get("subset") or [])
    if outputs and kind == "write_table":
        names += [c for c in op.get("columns") or [] if isinstance(c, str)]
    if outputs and kind == "rename":
        names += list(op.get("columns") or {}) if isinstance(op.get("columns"), dict) else []
    if kind == "sort":
        by = op.get("by")
        names += [by] if isinstance(by, str) else [b.get("column") if isinstance(b, dict) else b for b in by or []]
    return [n for n in names if isinstance(n, str)]


def _validate_scraper_export_columns(tasks: Any) -> None:
    """Regla determinista: si la tarea scraper fija la lista de columnas que exporta, el programa
    transform que lee ese archivo solo puede usar esas columnas (más las que la tarea menciona)."""
    index = {task.id: task for task in iter_tasks(tasks)}
    errors = []
    for task in index.values():
        if task.kind != "simple" or getattr(task.agent, "value", task.agent) != "transform":
            continue
        try:
            program = json.loads(task.instructions)
        except (TypeError, ValueError):
            continue
        if not isinstance(program, dict):
            continue
        files = {}
        for binding in task.inputs or []:
            origin = _scraper_origin(binding.source, index)
            if origin is None:
                continue
            text = origin.instructions or ""
            match = _EXPORT_COLUMNS.search(text)
            if match:
                files[binding.name] = (origin.id, [c.strip() for c in match.group(1).split(",")], text)
            elif '"read_table"' in (task.instructions or "") and f'"$input": "{binding.name}"' in json.dumps(program):
                # Sin la lista no se puede comprobar el programa que lee ese CSV: es la fuente de
                # columnas mal nombradas que solo fallan al ejecutar.
                errors.append(f"{task.id} lee el CSV de {origin.id}, pero esa tarea scraper no fija sus columnas: "
                              "escribe en sus instrucciones «Columnas exactas del CSV: a, b, c» (contexto, "
                              "page_status y campos) y usa esos nombres en el transform")
        if not files:
            continue
        ops = [op for op in program.get("operations") or [] if isinstance(op, dict)]
        by_name = {op.get("name"): op for op in ops}
        for op in ops:
            source = op.get("from")
            chain = []
            while isinstance(source, dict) and "$op" in source and source["$op"] in by_name and len(chain) < 50:
                chain.append(by_name[source["$op"]])
                source = chain[-1].get("from")
            reader = chain[-1] if chain else None
            if reader is None or reader.get("op") != "read_table":
                continue
            path = reader.get("path")
            if not (isinstance(path, dict) and path.get("$input") in files):
                continue
            # Columnas creadas por el camino (compute, group, rename) no vienen del archivo.
            created = set()
            for step in chain:
                if step.get("op") == "compute" and step.get("column"):
                    created.add(step["column"])
                if step.get("op") in ("group", "select", "rename", "join", "concat"):
                    created = None
                    break
            if created is None:
                continue
            origin_id, declared, text = files[path["$input"]]
            # La lista es exacta: el scraper exporta esas columnas y ninguna más (aunque el texto
            # mencione otras, como el field de urls_from).
            absent = [c for c in _referenced_columns(op, outputs=False) if c not in declared and c not in created]
            if absent:
                errors.append(f"{task.id}.{op.get('name')} usa {absent}, que la tarea {origin_id} no exporta "
                              f"(columnas: {', '.join(declared)})")
    if errors:
        raise ValueError("Columnas entre scraper y transform sin cuadrar (cada tarea scraper cuyo CSV lee un "
                         "transform fija «Columnas exactas del CSV: …», y el transform usa solo esos nombres): "
                         + " | ".join(errors))


def _input_refs(node: Any):
    if isinstance(node, dict):
        if "$input" in node:
            yield node
        for value in node.values():
            yield from _input_refs(value)
    elif isinstance(node, list):
        for value in node:
            yield from _input_refs(value)


def _validate_transform_input_paths(tasks: Any) -> None:
    """Regla determinista: {"$input": x, "path": p} solo entra en un objeto. Si la entrada x ya es
    un texto (p. ej. la ruta del archivo), una path más falla siempre al ejecutar."""
    import os
    index = {task.id: task for task in iter_tasks(tasks)}
    root = os.getcwd()
    errors = []
    for task in index.values():
        if task.kind != "simple" or getattr(task.agent, "value", task.agent) != "transform":
            continue
        try:
            program = json.loads(task.instructions)
        except (TypeError, ValueError):
            continue
        kinds = {}
        for binding in task.inputs or []:
            ref = binding.source
            origin = index.get(getattr(ref, "key", None)) if getattr(ref, "source", None) == "task" else None
            if origin is None:
                continue
            found, missing = _schema_at(getattr(origin, "output_schema", None),
                                        [part for part in (ref.path or "").split("/") if part])
            kind = getattr(getattr(found, "type", None), "value", getattr(found, "type", None))
            if not missing and kind in ("string", "number", "integer", "boolean"):
                kinds[binding.name] = kind
        for ref in _input_refs(program):
            if ref.get("path") and ref["$input"] in kinds:
                errors.append(f"{task.id}: {{\"$input\": \"{ref['$input']}\", \"path\": \"{ref['path']}\"}} — esa "
                              f"entrada ya es un {kinds[ref['$input']]}; quita path")
    # Rutas absolutas inventadas: un archivo de outputs/ fuera del proyecto no lo encuentra nadie.
    for task in index.values():
        for found in re.findall(r"(/(?:Users|home)/[^\s\"',;)]+/outputs/[^\s\"',;)]*)", task.instructions or ""):
            if not found.startswith(root + "/"):
                errors.append(f"{task.id}: la ruta {found} está fuera del proyecto; usa outputs/… relativa")
    if errors:
        raise ValueError("Referencias que fallarían al ejecutar: " + " | ".join(errors))


def _validate_transform_loop_paths(tasks: Any) -> None:
    """Regla determinista: un collect sobre las iteraciones de un loop solo lee campos que la tarea
    del cuerpo declara en su output_schema. Si no, el programa falla al ejecutar y el paso cae al
    respaldo con modelo."""
    index = {task.id: task for task in iter_tasks(tasks)}
    errors = []
    for task in index.values():
        if task.kind != "simple" or getattr(task.agent, "value", task.agent) != "transform":
            continue
        try:
            program = json.loads(task.instructions)
        except (TypeError, ValueError):
            continue
        bindings = {binding.name: binding.source for binding in (task.inputs or [])}
        for operation in program.get("operations") or []:
            source = operation.get("from") if operation.get("op") == "collect" else None
            if not isinstance(source, dict) or "$input" not in source or (source.get("path") or "") not in ("", "/"):
                continue
            ref = bindings.get(source["$input"])
            loop = index.get(getattr(ref, "key", None)) if getattr(ref, "source", None) == "task" else None
            if loop is None or loop.kind != "loop" or (ref.path or "").rstrip("/") != "/items":
                continue
            body = {child.id: child for child in iter_tasks(loop.body)}

            def check(pointer: str, base: Any = None, label: str = "") -> Any:
                parts = [part for part in pointer.split("/") if part]
                if base is None:
                    if len(parts) < 2 or parts[0] != "outputs":
                        return None
                    child = body.get(parts[1])
                    if child is None:
                        errors.append(f"{task.id}.{operation.get('name')}: {pointer}: {parts[1]!r} no es una "
                                      f"tarea del cuerpo de {loop.id} ({', '.join(body)})")
                        return None
                    base, parts = getattr(child, "output_schema", None), parts[2:]
                found, missing = _schema_at(base, parts)
                if missing:
                    errors.append(f"{task.id}.{operation.get('name')}: {label}{pointer}: no existe {missing}")
                return found
            explode = operation.get("explode")
            element = None
            if isinstance(explode, str):
                target = check(explode, label="explode ")
                element = getattr(target, "items", None) if getattr(target, "type", None) == "array" else None
            for pointer in (operation.get("fields") or {}).values():
                if isinstance(pointer, str):
                    if explode and element is not None:
                        check(pointer, element, f"(dentro de {explode}) ")
                    elif not explode:
                        check(pointer)
    if errors:
        raise ValueError("Rutas de collect que no existen en la tarea de origen (corrige la ruta o declara "
                         "el campo en el output_schema de esa tarea): " + " | ".join(errors[:6]))


_EMAIL_IN_TEXT = re.compile(r"[A-Za-z0-9._%+'\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def _validate_human_requests(tasks: Any) -> None:
    """La HumanTask publica sola su petición: no se admite otra tarea que la envíe.

    Regla determinista: una SimpleTask de mail o console que la HumanTask usa como
    entrada, o que la precede en la misma secuencia y escribe al mismo assignee,
    duplicaría la petición que el motor ya envía por el canal de la validación.
    """
    errors = []

    def visit(sequence: list) -> None:
        for position, task in enumerate(sequence):
            for _, children in _child_sequences(task):
                visit(children)
            if task.kind != "human":
                continue
            addresses = {item.lower() for item in _EMAIL_IN_TEXT.findall(task.assignee)}
            sources = {getattr(item.source, "key", None) for item in task.inputs
                       if getattr(item.source, "source", None) == "task"}
            for previous in sequence[:position]:
                if previous.kind != "simple" or getattr(previous.agent, "value", previous.agent) not in {"mail", "console", "messaging"}:
                    continue
                text = f"{previous.instructions} {previous.title}".lower()
                if previous.id in sources or (addresses and any(address in text for address in addresses)):
                    errors.append(
                        f"{previous.id}: la HumanTask {task.id} ya envía la petición a {task.assignee} y recoge "
                        "la respuesta por su canal (channel). Elimina esta tarea y pon el texto de la petición "
                        f"en las instructions de {task.id}."
                    )

    visit(list(tasks))
    if errors:
        raise ValueError("Petición humana duplicada: " + " | ".join(errors))


def build_plan_model(registry: Any, *, require_output_schema: bool = False) -> type[BaseModel]:
    """Construye Plan con los IDs disponibles actualmente en el registro.

    Llamar después de cargar los módulos de agentes. El Enum es una instantánea:
    si cambia el catálogo, construir de nuevo Plan y la salida estructurada del
    planner. El registro solo se consulta; no se modifican ni ejecutan sus agentes.

    El esquema usa una unión simple de cinco modelos, sin discriminador
    recursivo. Pydantic valida el árbol completo; el soporte del esquema de
    herramientas en el proveedor del LLM debe comprobarse por separado.
    """
    agent_ids = _registry_agent_ids(registry)
    AgentName = Enum(
        "AgentName",
        {f"AGENT_{index}": agent_id for index, agent_id in enumerate(agent_ids)},
        type=str,
        module=__name__,
    )
    AgentName.__doc__ = "Identificadores de los agentes registrados."

    class SimpleTask(_OutputTask):
        """Trabajo ejecutado por un único agente del registro."""

        kind: Literal["simple"]
        agent: AgentName

    class BranchBody(_PlanModel):
        """Secuencia privada de una rama y dato que se exportará como value."""

        tasks: list[Task]
        result: DataRef | None = None

    class Case(BranchBody):
        """Rama de if o switch con un valor escalar JSON estricto."""

        value: JSONScalar

    class ConditionalTask(_TaskBase):
        """Selecciona una rama y devuelve case, is_default y value.

        case contiene el valor elegido o null para la rama por defecto.
        is_default indica explícitamente si se ejecutó esa rama. Así, un caso
        con valor null o con el texto 'default' sigue siendo inequívoco.
        value contiene la salida referenciada por result, o null si no hay.
        Este módulo valida el plan, pero no calcula ese resultado.
        """

        kind: Literal["conditional"]
        mode: Literal["if", "switch"]
        condition: Condition | None = None
        selector: DataRef | None = None
        cases: list[Case] = Field(min_length=1)
        default_case: BranchBody | None = None

        @model_validator(mode="after")
        def validate_branches(self):
            if self.mode == "if":
                if self.condition is None or self.selector is not None:
                    raise ValueError(
                        "Un if exige condition y no admite selector."
                    )
                if self.default_case is not None:
                    raise ValueError("Un if no admite default_case.")
                values = [case.value for case in self.cases]
                if (
                    len(values) != 2
                    or any(type(value) is not bool for value in values)
                    or set(values) != {True, False}
                ):
                    raise ValueError(
                        "Un if exige exactamente los casos booleanos true "
                        "y false; 1 y 0 no sustituyen a esos booleanos."
                    )
            else:
                if self.selector is None or self.condition is not None:
                    raise ValueError(
                        "Un switch exige selector y no admite condition."
                    )
                if self.default_case is None:
                    raise ValueError(
                        "Un switch exige default_case, aunque sus tareas "
                        "puedan estar vacías."
                    )
                values = [_scalar_identity(case.value) for case in self.cases]
                if len(values) != len(set(values)):
                    raise ValueError(
                        "Un switch no admite casos duplicados: 1 y 1.0 "
                        "son el mismo valor numérico; true y 1 son distintos."
                    )
            return self

    class LoopTask(_TaskBase):
        """Adquiere una lista y ejecuta body para cada elemento.

        get_transactions se ejecuta una vez por entrada al bucle. Sus salidas
        quedan disponibles en el ámbito de entrada. El alias del elemento y
        las salidas de body son locales a cada iteración. El resultado del
        control es un objeto de resumen con items, processed_count y
        failed_count; este módulo no lo calcula.
        """

        kind: Literal["loop"]
        get_transactions: list[Task] = Field(default_factory=list)
        collection: DataRef
        item_name: Identifier
        body: list[Task] = Field(min_length=1)
        max_items: PositiveInteger | None = Field(
            default=None,
            description=(
                "Límite explícito, solo si lo solicitó el usuario. "
                "null significa recorrer la colección completa."
            ),
        )

    class HumanTask(_OutputTask):
        """Pide una aprobación o un dato a una persona y espera su respuesta.

        El motor publica la petición por el canal indicado (orchestration/executor/
        human.py): correo al assignee, item en una cola de Robot Console o la
        consola de depuración del terminal.
        """

        kind: Literal["human"]
        assignee: NonBlankString = Field(
            description="Persona o rol que responde. Con channel=mail, su dirección de correo."
        )
        channel: Literal["auto", "mail", "robot_console", "messaging", "terminal"] = Field(
            default="auto",
            description=(
                "Por dónde se pide la respuesta. auto: correo si assignee es una "
                "dirección, Telegram/Slack si empieza por 'telegram'/'slack:'; si no, "
                "el canal configurado por defecto. messaging: assignee 'telegram', "
                "'telegram:<chat>' o 'slack:#canal'."
            ),
        )
        timeout_seconds: PositiveInteger | None = None
        on_timeout: Literal["block", "fail", "default"] = "block"
        timeout_default_json: str | None = Field(
            default=None,
            description=(
                "Solo con on_timeout='default': respuesta JSON que se usa si vence "
                "el plazo, con la forma de output_schema (p. ej. una aprobación denegada)."
            ),
        )

        @model_validator(mode="after")
        def timeout_default_is_consistent(self):
            if self.on_timeout == "default":
                if self.timeout_seconds is None:
                    raise ValueError("on_timeout='default' necesita timeout_seconds.")
                if not self.timeout_default_json:
                    raise ValueError("on_timeout='default' necesita timeout_default_json.")
                try:
                    json.loads(self.timeout_default_json)
                except ValueError as exc:
                    raise ValueError("timeout_default_json debe ser JSON válido.") from exc
            elif self.timeout_default_json is not None:
                raise ValueError("timeout_default_json solo se usa con on_timeout='default'.")
            return self

    class EventWaitTask(_OutputTask):
        """Espera un evento correlacionado; requiere un adaptador en el motor."""

        kind: Literal["event_wait"]
        event_source: NonBlankString
        event_name: NonBlankString
        correlation: list[EventCorrelation] = Field(min_length=1)
        timeout_seconds: PositiveInteger | None = Field(
            description=(
                "Segundos máximos de espera. Es obligatorio indicar un "
                "número positivo o null para una espera sin límite temporal."
            )
        )
        on_timeout: Literal["block", "fail"] = "block"
        output_type: Literal["object"] = "object"

        @field_validator("correlation")
        @classmethod
        def unique_correlation_fields(
            cls, value: list[EventCorrelation]
        ) -> list[EventCorrelation]:
            fields = [entry.field for entry in value]
            if len(fields) != len(set(fields)):
                raise ValueError(
                    "Los campos de correlation deben ser únicos por espera."
                )
            return value

    # No añadir un discriminador recursivo: algunas conversiones a herramientas
    # resuelven referencias sin actualizar discriminator.mapping.
    Task = Union[
        SimpleTask, ConditionalTask, LoopTask, HumanTask, EventWaitTask
    ]

    class Plan(_PlanModel):
        """Plan estructurado, con tareas ejecutables o bloqueos explicados."""

        objective: NonBlankString
        tasks: list[Task]
        responsibilities: list[Responsibility] = Field(default_factory=list)
        blockers: list[NonBlankString]

        @model_validator(mode="after")
        def validate_plan(self):
            if require_output_schema:
                missing = [task.id for task in iter_tasks(self.tasks)
                           if task.kind in {"simple", "human", "event_wait"} and task.output_schema is None]
                if missing:
                    raise ValueError(f"Los nuevos planes requieren output_schema en cada tarea de salida: {', '.join(missing)}.")
            _validate_complete_plan(self)
            _validate_agent_instructions(self.tasks)
            _validate_human_requests(self.tasks)
            if require_output_schema:  # solo planes nuevos: no retira recetas guardadas
                _validate_bulk_reads_use_scraper(self.tasks, agent_ids)
                _validate_transform_loop_paths(self.tasks)
                _validate_page_status_values(self.tasks)
                _validate_transform_table_outputs(self.tasks)
                _validate_scraper_export_columns(self.tasks)
                _validate_transform_input_paths(self.tasks)
            return self

        def get_supervision_specs(self) -> list[dict[str, Any]]:
            """Devuelve los ámbitos root y responsabilidades explícitas.

            agent_ids se deriva de todas las SimpleTask descendientes,
            incluidas las ramas posibles. requires_supervisor solo expresa
            si intervienen varios agentes: no crea un supervisor ni modifica
            el registro, el plan o el orden de ejecución.
            """
            return _supervision_specs(self)

    # Resolver en el espacio de nombres de ESTA llamada evita mezclar modelos
    # al construir planes para distintos registros dentro del mismo proceso.
    namespace = {
        "AgentName": AgentName,
        "Task": Task,
        "SimpleTask": SimpleTask,
        "ConditionalTask": ConditionalTask,
        "LoopTask": LoopTask,
        "HumanTask": HumanTask,
        "EventWaitTask": EventWaitTask,
        "BranchBody": BranchBody,
        "Case": Case,
    }
    for model in (
        SimpleTask,
        BranchBody,
        Case,
        ConditionalTask,
        LoopTask,
        HumanTask,
        EventWaitTask,
        Plan,
    ):
        model.model_rebuild(force=True, _types_namespace=namespace)

    return Plan


__all__ = [
    "build_plan_model",
    "register_instruction_validator",
    "iter_tasks",
    "DataRef",
    "InputBinding",
    "Predicate",
    "Condition",
    "EventCorrelation",
    "Responsibility",
    "OutputSchema",
    "OutputProperty",
]


register_instruction_validator("excel", _no_calculations_in_office_agent)
register_instruction_validator("document", _document_agent_only_reads)
