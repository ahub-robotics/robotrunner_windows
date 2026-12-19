"""Visualiza el Plan Pydantic como flujo Mermaid y como HTML.

Guardar como orchestration/workflow_visualizer.py.

    plan = result["structured_response"]
    visualize_workflow(plan, "workflow.html")

El flujo representa la definición del plan, no una ejecución completada.
Las responsabilidades se dibujan en otra vista para no confundir delegación
con orden de ejecución. No se invocan agentes ni herramientas del proceso.

Python necesita Pydantic, que ya utiliza el proyecto. El HTML carga Mermaid
12.3.0 desde CDN. mermaid_js_path permite insertar un bundle clásico local
mermaid.min.js para obtener un HTML sin esa dependencia de red.
"""

from __future__ import annotations

import base64
import json
import re
import textwrap
import webbrowser
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel


MERMAID_URL = "https://cdn.jsdelivr.net/npm/mermaid@12.3.0/dist/mermaid.min.js"

_STYLES = """
    classDef simple fill:#eff6ff,stroke:#2563eb,color:#172554
    classDef conditional fill:#fff7ed,stroke:#ea580c,color:#431407
    classDef loop fill:#ecfdf5,stroke:#059669,color:#064e3b
    classDef human fill:#faf5ff,stroke:#a855f7,color:#3b0764
    classDef event_wait fill:#ecfeff,stroke:#0891b2,color:#164e63
    classDef supervisor fill:#ede9fe,stroke:#7c3aed,color:#2e1065
    classDef aux fill:#f8fafc,stroke:#64748b,color:#0f172a
    classDef boundary fill:#f1f5f9,stroke:#334155,color:#0f172a
    classDef blocked fill:#fff7ed,stroke:#ea580c,color:#431407
    classDef failed fill:#fef2f2,stroke:#dc2626,color:#450a0a
""".strip("\n")


def _label(value: Any, width: int = 42) -> str:
    """Envuelve texto y escapa símbolos sin permitir sintaxis Mermaid adicional.

    Los saltos generados son LF reales dentro de las comillas, no <br>.
    Las entidades Mermaid se generan en una sola pasada para no reescaparlas.
    """
    lines = []
    for line in str(value).splitlines() or [""]:
        normalized = " ".join(line.split())
        lines.extend(textwrap.wrap(normalized, width, break_on_hyphens=False) or [""])
    symbols = set('#&"\'<>|`\\%{}[]$;')
    return "\n".join(
        "".join(f"#{ord(char)};" if char in symbols else char for char in line)
        for line in lines
    )


@dataclass(frozen=True)
class _Exit:
    """Salida NORMAL que puede continuar; los timeouts no entran en esta lista."""

    node: str
    label: str = ""


class _Diagram:
    """Constructor pequeño: nodos internos seguros y aristas explícitas."""

    def __init__(self):
        self.lines = ["flowchart TD"]
        self.counter = 0

    def node(self, text: str, kind: str = "aux", shape: str = "box") -> str:
        node_id = f"n{self.counter}"
        self.counter += 1
        openings = {"box": '["', "diamond": '{"', "round": '(["', "group": '[["'}
        closings = {"box": '"]', "diamond": '"}', "round": '"])', "group": '"]]'}
        self.lines.append(
            f"    {node_id}{openings[shape]}{_label(text)}{closings[shape]}:::{kind}"
        )
        return node_id

    def edge(self, source: str, target: str, label: str = "") -> None:
        annotation = f'|"{_label(label)}"|' if label else ""
        self.lines.append(f"    {source} -->{annotation} {target}")

    def connect(self, exits: list[_Exit], target: str) -> None:
        for exit_port in exits:
            self.edge(exit_port.node, target, exit_port.label)

    def source(self) -> str:
        return "\n".join([*self.lines, _STYLES]) + "\n"


def _validated_plan(plan: BaseModel) -> BaseModel:
    """Revalida una copia para detectar también cambios manuales posteriores."""
    if not isinstance(plan, BaseModel) or not callable(
        getattr(plan, "get_supervision_specs", None)
    ):
        raise TypeError(
            "Pasa el objeto Plan de result['structured_response'], construido "
            "con build_plan_model(registry). No pases el agente planner."
        )
    return type(plan).model_validate(plan.model_dump(mode="json"))


def _reference(reference: dict) -> str:
    prefix = "Tarea" if reference["source"] == "task" else "Elemento"
    return f"{prefix} {reference['key']}{reference.get('path', '')}"


def _condition_text(condition: dict) -> str:
    """Muestra la condición declarada, sin evaluarla ni ejecutar expresiones."""
    operators = {"eq": "=", "ne": "≠", "lt": "<", "lte": "≤", "gt": ">", "gte": "≥"}
    predicates = []
    for predicate in condition["predicates"]:
        left = _reference(predicate["left"])
        operator = predicate["operator"]
        if operator in {"is_empty", "is_not_empty"}:
            comparison = "está vacío" if operator == "is_empty" else "no está vacío"
            predicates.append(f"{left} {comparison}")
        else:
            right = predicate["right"]
            value = (
                _reference(right) if isinstance(right, dict)
                else json.dumps(right, ensure_ascii=False, allow_nan=False)
            )
            predicates.append(f"{left} {operators[operator]} {value}")
    if len(predicates) == 1:
        return predicates[0]
    heading = "Todas (Y):" if condition["mode"] == "all" else "Alguna (O):"
    return heading + "\n" + "\n".join(predicates)


def _sequence(diagram: _Diagram, tasks: list[dict]) -> tuple[str | None, list[_Exit]]:
    first = None
    previous: list[_Exit] = []
    for task in tasks:
        entry, exits = _task(diagram, task)
        if first is None:
            first = entry
        diagram.connect(previous, entry)
        previous = exits
    return first, previous


def _branch(diagram: _Diagram, origin: str, tasks: list[dict], join: str, label: str):
    entry, exits = _sequence(diagram, tasks)
    if entry is None:
        # Una rama vacía sigue siendo un camino posible, visible y diferente.
        entry = diagram.node("Sin tareas")
        exits = [_Exit(entry)]
    diagram.edge(origin, entry, label)
    diagram.connect(exits, join)


def _task(diagram: _Diagram, task: dict) -> tuple[str, list[_Exit]]:
    kind = task["kind"]
    title = task["title"]

    if kind == "simple":
        node = diagram.node(f"{title}\nAgente: {task['agent']}", kind)
        return node, [_Exit(node)]

    if kind in {"human", "event_wait"}:
        detail = (
            f"Humano: {task['assignee']}"
            if kind == "human"
            else f"Evento: {task['event_name']}"
        )
        node = diagram.node(f"{title}\n{detail}", kind, "round")
        timeout = task.get("timeout_seconds")
        if timeout is not None:
            policy = task["on_timeout"]
            state = "Bloqueado" if policy == "block" else "Fallido"
            terminal = diagram.node(
                f"{state}\n{task['id']}",
                "blocked" if policy == "block" else "failed",
                "round",
            )
            diagram.edge(node, terminal, f"Timeout: {timeout} s")
        success = (
            "Respuesta humana validada" if kind == "human" else "Evento correlacionado"
        )
        return node, [_Exit(node, success)]

    if kind == "conditional":
        mode = task["mode"]
        # Un switch grande se dibuja como una cadena de comparaciones del mismo
        # selector para evitar una fila con decenas de ramas horizontales.
        ladder = mode == "switch" and len(task["cases"]) > 4
        decision = (
            _condition_text(task["condition"])
            if mode == "if"
            else f"Selector: {_reference(task['selector'])}"
        )
        entry = diagram.node(
            f"{title}\n{mode.upper()}\n{decision}", kind,
            "box" if ladder else "diamond",
        )
        join = diagram.node("Continuar tras la rama", "aux", "round")
        previous_check = entry
        for index, case in enumerate(task["cases"]):
            value = json.dumps(case["value"], ensure_ascii=False, allow_nan=False)
            label = ("Sí" if case["value"] is True else "No") if mode == "if" else f"Caso {value}"
            origin = entry
            if ladder:
                origin = diagram.node(f"¿Valor del selector = {value}?", kind, "diamond")
                diagram.edge(previous_check, origin, "No" if index else "")
                previous_check = origin
                label = "Sí"
            _branch(diagram, origin, case["tasks"], join, label)
        if task["default_case"] is not None:
            _branch(
                diagram, previous_check if ladder else entry,
                task["default_case"]["tasks"], join, "Por defecto",
            )
        return entry, [_Exit(join)]

    if kind == "loop":
        entry = diagram.node(
            f"Bucle: {title}\nColección: {_reference(task['collection'])}",
            kind, "group",
        )
        acquired, acquisition_exits = _sequence(diagram, task["get_transactions"])
        limit = task.get("max_items")
        question = f"¿Queda un elemento?\nElemento: {task['item_name']}"
        if limit is not None:
            question = (
                f"¿Queda un elemento dentro del límite?\n"
                f"Elemento: {task['item_name']}\nMáximo: {limit} elementos"
            )
        check = diagram.node(question, kind, "diamond")
        if acquired is None:
            diagram.edge(entry, check, "Colección ya disponible")
        else:
            diagram.edge(entry, acquired, "Obtener transacciones")
            diagram.connect(acquisition_exits, check)
        body_entry, body_exits = _sequence(diagram, task["body"])
        diagram.edge(check, body_entry, "Sí: procesar un elemento")
        advance = diagram.node(f"Avanzar {task['item_name']}", kind)
        diagram.connect(body_exits, advance)
        diagram.edge(advance, check)
        end = diagram.node(f"Salir del bucle: {task['item_name']}", kind, "round")
        diagram.edge(check, end, "Lista agotada")
        if limit is not None:
            # Camino independiente: no equivale a agotar la lista ni a N éxitos.
            limit_exit = diagram.node(f"Límite de {limit} elementos alcanzado", kind)
            diagram.edge(check, limit_exit, "Límite alcanzado")
            diagram.edge(limit_exit, end)
        return entry, [_Exit(end)]

    raise ValueError(f"Tipo de tarea no soportado: {kind!r}.")


def _flow_source(data: dict) -> str:
    diagram = _Diagram()
    start = diagram.node("Inicio del plan", "boundary", "round")
    if data["blockers"]:
        blocked = diagram.node(
            "Plan bloqueado\n" + "\n".join(data["blockers"]), "blocked", "round"
        )
        diagram.edge(start, blocked)
        return diagram.source()
    first, exits = _sequence(diagram, data["tasks"])
    diagram.edge(start, first)
    end = diagram.node("Fin previsto", "boundary", "round")
    diagram.connect(exits, end)
    return diagram.source()


def _responsibility_source(plan: BaseModel, data: dict) -> str:
    if data["blockers"]:
        return _flow_source(data)
    diagram = _Diagram()
    specs = plan.get_supervision_specs()
    nodes = {}
    for scope in specs:
        agents = ", ".join(scope["agent_ids"])
        role = "Supervisor requerido" if scope["requires_supervisor"] else "Responsabilidad"
        text = f"{role}: {scope['scope_id']}\n{scope['objective']}"
        text += f"\nAgentes: {agents}" if agents else "\nTrabajo humano o control del flujo"
        nodes[scope["scope_id"]] = diagram.node(
            text, "supervisor" if scope["requires_supervisor"] else "aux", "group"
        )
    for scope in specs:
        if scope["parent_scope_id"] is not None:
            diagram.edge(nodes[scope["parent_scope_id"]], nodes[scope["scope_id"]], "Delega")
    return diagram.source()


def workflow_to_mermaid(
    plan: BaseModel,
    *,
    view: Literal["workflow", "responsibilities"] = "workflow",
) -> str:
    """Devuelve Mermaid reutilizable en Markdown, documentación o un visor."""
    if view not in {"workflow", "responsibilities"}:
        raise ValueError("view debe ser 'workflow' o 'responsibilities'.")
    validated = _validated_plan(plan)
    data = validated.model_dump(mode="json")
    return _flow_source(data) if view == "workflow" else _responsibility_source(validated, data)


def visualize_workflow(
    plan: BaseModel,
    output_path: str | Path = "workflow.html",
    *,
    open_browser: bool = True,
    show_responsibilities: bool = True,
    mermaid_js_path: str | Path | None = None,
) -> Path:
    """Guarda un visor HTML y, opcionalmente, lo abre en el navegador.

    Recibe el objeto Plan de result['structured_response'] y devuelve la ruta
    absoluta del HTML. El visor permite cambiar de vista, ajustar el zoom y
    descargar el SVG o el Mermaid de la vista seleccionada.

    Por defecto necesita internet para cargar Mermaid desde CDN. Para generar
    un archivo sin esa dependencia, pasa la ruta de un bundle clásico local
    mermaid.min.js mediante mermaid_js_path; el bundle se incrusta en el HTML.
    Abrir este HTML solo dibuja el plan: no ejecuta ninguna de sus tareas.
    """
    validated = _validated_plan(plan)
    data = validated.model_dump(mode="json")
    diagrams = {"workflow": _flow_source(data)}
    if show_responsibilities:
        diagrams["responsibilities"] = _responsibility_source(validated, data)

    script_url = MERMAID_URL
    if mermaid_js_path is not None:
        # Una URL data evita que un </script> dentro del bundle cierre el HTML.
        bundle = Path(mermaid_js_path).expanduser().read_bytes()
        script_url = "data:text/javascript;base64," + base64.b64encode(bundle).decode("ascii")

    tabs = '<button data-view="workflow" aria-pressed="true">Flujo del proceso</button>'
    if show_responsibilities:
        tabs += '<button data-view="responsibilities" aria-pressed="false">Responsabilidades</button>'
    sources = "\n".join(
        f'<pre id="source-{name}" hidden>{escape(source)}</pre>'
        for name, source in diagrams.items()
    )
    replacements = {
        "__OBJECTIVE__": escape(data["objective"]),
        "__TABS__": tabs,
        "__SOURCES__": sources,
        "__MERMAID_SCRIPT__": escape(script_url, quote=True),
    }
    # Una sola pasada: un token literal dentro del plan no vuelve a sustituirse.
    page = re.sub(
        r"__OBJECTIVE__|__TABS__|__SOURCES__|__MERMAID_SCRIPT__",
        lambda match: replacements[match.group()],
        _HTML,
    )
    output = Path(output_path).expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(page, encoding="utf-8")
    if open_browser:
        webbrowser.open(output.as_uri(), new=2)
    return output


_HTML = """<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Workflow del plan</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f1f5f9;color:#0f172a;font:15px/1.5 system-ui,sans-serif}
header{padding:24px 28px 18px;background:white;border-bottom:1px solid #e2e8f0}
h1{font-size:24px;line-height:1.3;max-width:1200px;margin:0 0 10px}p{margin:8px 0;color:#475569}
.bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:16px}
button{padding:8px 13px;background:white;border:1px solid #cbd5e1;border-radius:7px;color:#0f172a;cursor:pointer;font:inherit}
button:hover{background:#f1f5f9}button[aria-pressed=true]{color:white;background:#1e3a8a;border-color:#1e3a8a}
button:focus-visible{outline:3px solid #93c5fd;outline-offset:2px}button:disabled{opacity:.45;cursor:default}
.spacer{flex:1}.legend{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px;font-size:12px}
.legend span{padding:3px 9px;border-radius:4px;border-left:4px solid var(--c);background:#f8fafc}
main{padding:18px 24px}#status{margin:0 0 10px;color:#475569}#viewport{height:70vh;min-height:380px;overflow:auto;background:white;border:1px solid #e2e8f0;border-radius:10px;padding:24px}
#canvas{width:max-content;min-width:100%;text-align:center}#canvas svg{display:block;margin:auto;max-width:none!important}
footer{padding:0 28px 20px;color:#64748b;font-size:13px}#hint{font-size:13px}
</style>
</head>
<body>
<header>
<h1>__OBJECTIVE__</h1>
<p>Vista estática del plan. Los colores indican tipos de tarea, no su estado de ejecución.</p>
<div class="bar">
__TABS__
<span class="spacer"></span>
<button id="fit">Ajustar</button><button id="out" aria-label="Reducir zoom">−</button><button id="in" aria-label="Ampliar zoom">+</button>
<button id="svg" disabled>Descargar SVG</button><button id="mermaid">Descargar Mermaid</button>
</div>
<div class="legend">
<span style="--c:#2563eb">Simple</span><span style="--c:#ea580c">Condicional</span>
<span style="--c:#059669">Bucle</span><span style="--c:#a855f7">Humana</span>
<span style="--c:#0891b2">Espera de evento</span><span style="--c:#7c3aed">Supervisión</span>
</div>
<p id="hint">Las flechas del flujo muestran la continuación prevista. Las esperas avanzan al recibir su respuesta o evento; un timeout bloqueado o fallido no continúa por la ruta normal.</p>
</header>
<main><p id="status" role="status">Cargando el diagrama…</p><div id="viewport"><div id="canvas"></div></div></main>
<footer>Los bucles se muestran como plantillas: cada elemento recorrerá su cuerpo. Las referencias de datos no se dibujan como transiciones.</footer>
__SOURCES__
<script src="__MERMAID_SCRIPT__"></script>
<script>
const canvas=document.getElementById('canvas'), viewport=document.getElementById('viewport');
const statusLine=document.getElementById('status'), svgButton=document.getElementById('svg');
let selected='workflow', svgText='', baseWidth=0, baseHeight=0, scale=1, requestNumber=0;
const source=()=>document.getElementById('source-'+selected).textContent;
function resize(){const svg=canvas.querySelector('svg');if(!svg)return;svg.style.width=(baseWidth*scale)+'px';svg.style.height=(baseHeight*scale)+'px';}
function fit(){if(!baseWidth)return;scale=Math.min(1,Math.max(.03,(viewport.clientWidth-50)/baseWidth));resize();viewport.scrollTo(0,0);}
function download(content,type,name){const url=URL.createObjectURL(new Blob([content],{type}));const a=document.createElement('a');a.href=url;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}
async function show(name){
 selected=name;const ticket=++requestNumber;svgText='';svgButton.disabled=true;statusLine.textContent='Dibujando…';
 document.querySelectorAll('[data-view]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.view===name)));
 document.getElementById('hint').textContent=name==='workflow'
  ? 'Las flechas muestran la continuación prevista. Las esperas avanzan con una respuesta válida o un evento correlacionado; un timeout no continúa por la ruta normal.'
  : 'Las flechas indican delegación. «Supervisor requerido» es una especificación del plan; no significa que el supervisor ya se haya creado.';
 try{
  const result=await mermaid.render('diagram_'+ticket,source());if(ticket!==requestNumber)return;
  canvas.innerHTML=result.svg;svgText=result.svg;const svg=canvas.querySelector('svg');const box=svg.viewBox.baseVal;
  baseWidth=box.width||svg.getBoundingClientRect().width;baseHeight=box.height||svg.getBoundingClientRect().height;
  fit();statusLine.textContent='';svgButton.disabled=false;
 }catch(error){if(ticket!==requestNumber)return;canvas.replaceChildren();baseWidth=0;statusLine.textContent='No se pudo dibujar el diagrama: '+String(error);}
}
document.querySelectorAll('[data-view]').forEach(b=>b.addEventListener('click',()=>show(b.dataset.view)));
document.getElementById('fit').onclick=fit;
document.getElementById('in').onclick=()=>{scale=Math.min(5,scale*1.25);resize();};
document.getElementById('out').onclick=()=>{scale=Math.max(.03,scale/1.25);resize();};
document.getElementById('svg').onclick=()=>{if(svgText)download(svgText,'image/svg+xml',selected+'.svg');};
document.getElementById('mermaid').onclick=()=>download(source(),'text/plain;charset=utf-8',selected+'.mmd');
if(window.mermaid){
 mermaid.initialize({startOnLoad:false,securityLevel:'strict',theme:'default',layout:'dagre',htmlLabels:false,maxTextSize:1000000,
  flowchart:{htmlLabels:false,useMaxWidth:false,curve:'linear',nodeSpacing:30,rankSpacing:45}});
 show('workflow');
}else{statusLine.textContent='No se pudo cargar Mermaid. Comprueba la conexión al CDN o genera el HTML con mermaid_js_path apuntando a un bundle local mermaid.min.js.';}
</script>
</body>
</html>
"""


__all__ = ["visualize_workflow", "workflow_to_mermaid"]
