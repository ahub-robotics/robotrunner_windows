"""Proyección compacta y determinista del sobre JSON de agent-desktop.

El CLI imprime un único sobre {version, ok, command, data|error}. Aquí se reduce a
lo que el agente necesita para decidir, para ahorrar tokens sin perder datos de
decisión:
- snapshot/find: líneas de texto 'rol "nombre" =valor [estados] eN' bajo una cabecera
  con el snapshot_id (la ref completa es @<snapshot_id>:eN).
- acciones: delivery, post_state, surfaces y efecto observado.
- errores: code, delivery, retry y una indicación fija por código (nunca el texto
  libre del modelo); sugerencia y detalles útiles del propio CLI.
"""
from __future__ import annotations

import json
from typing import Any

# Indicaciones fijas por código de error (tabla de Errors and recovery de agent-desktop).
NO_FOCUS_NEXT = ("Este robot trabaja sin foco: las teclas no llegan, no es un bloqueo. Edita el texto con "
                 "desktop_set_value sobre el campo (valor final completo; si hay que añadir, lee antes el "
                 "actual con desktop_get), usa menús con snapshot surface=menubar y click, y guarda con "
                 "desktop_save_document (sin foco). Verifica el resultado.")

NEXT_STEP = {
    "PERM_DENIED": "Falta un permiso del sistema (Accesibilidad). No se arregla reintentando: "
                   "devuelve __rpa_failure__ indicando que hay que concederlo.",
    "ELEMENT_NOT_FOUND": "No hay elemento o superficie que coincida: observa de nuevo (snapshot/find) "
                         "o abre antes el menú o diálogo.",
    "APP_NOT_FOUND": "La app no está abierta o el nombre no coincide: comprueba desktop_list_apps o "
                     "ábrela con desktop_launch.",
    "ACTION_FAILED": "La acción fue rechazada o su resultado contradice lo pedido: observa el estado "
                     "antes de cualquier otra acción.",
    "ACTION_NOT_SUPPORTED": "Ese elemento no admite la acción: usa otro comando u otro elemento.",
    "STALE_REF": "La ref ya no existe: haz un snapshot o find nuevo y usa su ref.",
    "SNAPSHOT_NOT_FOUND": "Ref de un snapshot inexistente: copia la ref completa de una observación reciente.",
    "AMBIGUOUS_TARGET": "Hay varias ventanas o elementos: elige window_id de candidates o acota con find/root.",
    "WINDOW_NOT_FOUND": "No existe esa ventana: usa desktop_list_windows.",
    "PLATFORM_NOT_SUPPORTED": "No disponible en esta plataforma: usa otro enfoque.",
    "TIMEOUT": "Tiempo agotado: si retry no es 'safe', observa antes de repetir.",
    "INVALID_ARGS": "Argumentos inválidos: corrígelos; repetir igual fallará igual.",
    "POLICY_DENIED": "Requiere entrada física o foco, desactivados en este robot: usa otra vía "
                     "(otro elemento, menú de la app, set_value) o informa del bloqueo.",
    "APP_UNRESPONSIVE": "La app no responde: espera y observa antes de actuar.",
    "NOT_INSTALLED": "agent-desktop no está instalado en este equipo: informa del bloqueo.",
    "OBSERVE_FIRST": "Observa (snapshot, find, get o is) antes de repetir esa acción.",
}

_MAX_VALUE = 160
_DROP_KEYS = {"process_instance", "steps", "witness_diff", "available_actions", "native_id",
              "interactive", "version"}


def _short(value: Any, limit: int = _MAX_VALUE) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _local_ref(ref: Any, snapshot_id: str | None) -> str | None:
    if not isinstance(ref, str) or not ref:
        return None
    prefix = f"@{snapshot_id}:" if snapshot_id else None
    return ref[len(prefix):] if prefix and ref.startswith(prefix) else ref


def node_line(node: dict, snapshot_id: str | None) -> str:
    parts = [str(node.get("role", "?"))]
    if node.get("name"):
        parts.append(json.dumps(_short(node["name"], 120), ensure_ascii=False))
    elif node.get("description"):
        parts.append("~" + json.dumps(_short(node["description"], 80), ensure_ascii=False))
    if node.get("value") not in (None, ""):
        parts.append("=" + json.dumps(_short(node["value"]), ensure_ascii=False))
    if node.get("states"):
        parts.append("[" + ",".join(map(str, node["states"])) + "]")
    if node.get("row_count") is not None or node.get("column_count") is not None:
        parts.append(f"[{node.get('row_count', '?')}x{node.get('column_count', '?')}]")
    if node.get("children_count") is not None and (node.get("subtree_truncated") or not node.get("children")):
        parts.append(f"(+{node['children_count']} sin leer)")
    elif node.get("subtree_truncated"):
        parts.append("(+cortado)")
    if node.get("bounds"):
        b = node["bounds"]
        parts.append("@" + ",".join(str(round(b.get(k, 0))) for k in ("x", "y", "width", "height")))
    ref = _local_ref(node.get("ref_id"), snapshot_id)
    if ref:
        parts.append(ref)
    return " ".join(parts)


def tree_lines(node: dict, snapshot_id: str | None, depth: int = 0) -> list[str]:
    """Aplana contenedores anónimos sin ref: sus hijos suben a su nivel."""
    anonymous = not node.get("ref_id") and not node.get("name") and node.get("value") in (None, "") \
        and not node.get("children_count") and depth > 0
    lines = [] if anonymous else ["  " * depth + node_line(node, snapshot_id)]
    child_depth = depth if anonymous else depth + 1
    for child in node.get("children") or []:
        if isinstance(child, dict):
            lines.extend(tree_lines(child, snapshot_id, child_depth))
    return lines


def _header(data: dict, kind: str) -> str:
    sid = data.get("snapshot_id")
    bits = [f"{kind} {sid}" if sid else kind]
    if data.get("app"):
        bits.append(f"app {data['app']}")
    window = data.get("window")
    if isinstance(window, dict):
        bits.append(f"ventana {json.dumps(_short(window.get('title', ''), 80), ensure_ascii=False)} "
                    f"id={window.get('id')}")
    if "ref_count" in data:
        bits.append(f"{data['ref_count']} refs")
    if data.get("complete") is False:
        bits.append("INCOMPLETO (usa skeleton/root o find)")
    line = " · ".join(bits)
    if sid:
        line += f"\nPara actuar: ref=@{sid}:eN"
    return line


def render_snapshot(data: dict) -> str:
    tree = data.get("tree")
    lines = tree_lines(tree, data.get("snapshot_id")) if isinstance(tree, dict) else []
    return _header(data, "snapshot") + "\n" + "\n".join(lines)


def _match_line(match: dict, snapshot_id: str | None) -> str:
    line = node_line(match, snapshot_id)
    named = [p for p in match.get("path") or [] if isinstance(p, str) and ":" in p][1:]
    if named:
        line += "  ← " + " > ".join(_short(p, 40) for p in named[-2:])
    return line


def render_find(data: dict) -> str:
    sid = data.get("snapshot_id")
    if "count" in data:
        return f"find: {data['count']} coincidencias"
    if "match" in data:
        match = data["match"]
        body = _match_line(match, sid) if isinstance(match, dict) else "sin coincidencias"
        return _header(data, "find") + "\n" + body
    matches = [m for m in data.get("matches") or [] if isinstance(m, dict)]
    head = _header(data, "find") + f"\n{data.get('total_matches', len(matches))} coincidencias"
    if data.get("truncated"):
        head += " (truncado: acota la búsqueda)"
    if not matches and data.get("roles_present"):
        head += "\nroles presentes: " + ", ".join(map(str, data["roles_present"][:40]))
    return head + ("\n" + "\n".join(_match_line(m, sid) for m in matches) if matches else "")


def _prune(value: Any, *, keep_bounds: bool) -> Any:
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if key in _DROP_KEYS or (key == "bounds" and not keep_bounds) or item in (None, [], {}):
                continue
            out[key] = _prune(item, keep_bounds=keep_bounds)
        return out
    if isinstance(value, list):
        return [_prune(item, keep_bounds=keep_bounds) for item in value]
    return value


def delivery_of(envelope: dict) -> str | None:
    body = envelope.get("data") if envelope.get("ok") else envelope.get("error")
    if not isinstance(body, dict):
        return None
    disposition = body.get("disposition")
    if not isinstance(disposition, dict) and isinstance(body.get("after_action"), dict):
        disposition = body["after_action"].get("disposition")
    return disposition.get("delivery") if isinstance(disposition, dict) else None


def render_error(envelope: dict) -> str:
    error = envelope.get("error") if isinstance(envelope.get("error"), dict) else {}
    code = str(error.get("code") or "ERROR")
    disposition = error.get("disposition") if isinstance(error.get("disposition"), dict) else {}
    out: dict[str, Any] = {"ok": False, "code": code, "message": _short(error.get("message", ""), 300)}
    if disposition:
        out["delivery"] = disposition.get("delivery")
        out["retry"] = disposition.get("retry")
    if error.get("suggestion"):
        out["suggestion"] = _short(error["suggestion"], 300)
    details = error.get("details") if isinstance(error.get("details"), dict) else {}
    for key in ("kind", "cause", "candidates", "selector", "roles_present", "effect"):
        if details.get(key) not in (None, [], {}):
            out[key] = _prune(details[key], keep_bounds=False)
    out["next"] = NEXT_STEP.get(code, "Observa el estado antes de decidir el siguiente paso.")
    cause = str(details.get("cause") or "")
    if "focus" in cause or "focus" in str(error.get("message", "")).lower():
        # The CLI suggests bringing the window forward or asking the user; this
        # robot never takes focus, but the same result is reachable semantically.
        out.pop("suggestion", None)
        out["next"] = NO_FOCUS_NEXT
    return json.dumps(out, ensure_ascii=False)


def render_success(command: str, data: Any, *, keep_bounds: bool = False) -> str:
    if not isinstance(data, dict):
        return json.dumps({"ok": True, "data": _prune(data, keep_bounds=keep_bounds)}, ensure_ascii=False)
    if command == "snapshot" and "tree" in data and "after_action" not in data:
        return render_snapshot(data)
    if command == "find":
        return render_find(data)
    out: dict[str, Any] = {"ok": True}
    report = data.get("after_action") if isinstance(data.get("after_action"), dict) else data
    if isinstance(report.get("disposition"), dict):
        out["delivery"] = report["disposition"].get("delivery")
    if "after_action" in data:
        # --wait-for/--wait-for-gone: basta saber que se cumplió; el árbol se pide aparte.
        for key in ("matched_selector", "gone", "elapsed_ms", "snapshot_id"):
            if key in data:
                out[key] = data[key]
    # En un éxito, details (auto_wait, lease...) y action no aportan decisión: fuera.
    rest = {k: v for k, v in report.items() if k not in {"disposition", "tree", "details", "action"}}
    out.update(_prune(rest, keep_bounds=keep_bounds))
    return json.dumps(out, ensure_ascii=False)


def parse_envelope(stdout: str) -> dict | None:
    for line in reversed([line for line in stdout.splitlines() if line.strip()]):
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and "ok" in value:
            return value
    return None


def limit_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    lines, used, kept = text.splitlines(), 0, []
    for line in lines:
        if used + len(line) + 1 > max_chars - 120:
            break
        kept.append(line)
        used += len(line) + 1
    omitted = len(lines) - len(kept)
    if not kept:  # una sola línea enorme (JSON): corta y avisa
        return text[:max_chars - 120] + f"\n… salida recortada ({len(text)} caracteres)"
    return "\n".join(kept) + (f"\n… {omitted} líneas omitidas: acota con find, skeleton=true o root=<ref>")
