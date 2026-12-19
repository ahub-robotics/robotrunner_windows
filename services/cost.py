"""Contabilidad de llamadas y costes informados por el proveedor.

El total suma exclusivamente llamadas LLM. El importe atribuido a una herramienta
es un desglose del mismo coste, correlacionado por tool_call_id; nunca un cargo
adicional. Un coste no informado permanece como null en el registro.
Las llamadas son las invocaciones observadas por los callbacks de LangChain.
El middleware de modelos desactiva los reintentos internos del SDK y realiza
cada reintento como otra invocación observable. Un fallo sin respuesta conserva
coste desconocido; los eventos informativos de transporte no suman cargos.
"""
from __future__ import annotations

import json
import math
import time
from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock

CHARS_PER_TOKEN = 4
_CONTEXT_FIELDS = {
    "workflow_run_id", "agent_id", "task_id", "task_path", "attempt", "scope_id",
}


def _timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _known_cost(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _count(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _metrics():
    return {
        "llm_calls": 0, "llm_completed": 0, "llm_errors": 0,
        "tool_calls": 0, "tool_errors": 0, "agent_calls": 0, "agent_errors": 0,
        "cost_usd": 0.0, "calls_with_cost": 0, "calls_without_cost": 0,
        "input_tokens": 0, "output_tokens": 0,
        "duration_llm_s": 0.0, "duration_tool_s": 0.0, "duration_agent_s": 0.0,
        "tool_output_chars": 0, "tool_output_tokens_est": 0,
        "attributed_cost_usd": 0.0,
    }


class CostTracker:
    """Acumula una ejecución o varias; las operaciones son seguras entre hilos."""

    def __init__(self, jsonl_path="logs/cost.jsonl"):
        self.jsonl_path = Path(jsonl_path)
        self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        self.events = []
        self._lock = RLock()
        self._execution = 0
        self._execution_ids = {}
        self._execution_steps = {}
        self._workflow_run_id = None
        self._started_at = None
        self._seen = {}
        self._tool_sources = {}
        self._known_tool_keys = set()
        self._tool_claims = {}
        self._pending_tool_cost = {}
        self._totals = {"executions": 0, **_metrics()}
        self._by_tool = {}
        self._by_agent = {}

    @property
    def current_execution(self):
        with self._lock:
            return self._execution

    def start_execution(self, workflow_run_id=None):
        """La misma ejecución identificada se inicia una sola vez."""
        with self._lock:
            if workflow_run_id is not None:
                workflow_run_id = str(workflow_run_id)
                if workflow_run_id in self._execution_ids:
                    self._execution = self._execution_ids[workflow_run_id]
                    self._workflow_run_id = workflow_run_id
                    return self._execution
            self._totals["executions"] += 1
            self._execution = self._totals["executions"]
            self._execution_steps[self._execution] = 0
            self._workflow_run_id = workflow_run_id
            if workflow_run_id is not None:
                self._execution_ids[workflow_run_id] = self._execution
            if self._started_at is None:
                self._started_at = time.perf_counter()
            return self._execution

    def next_step(self):
        with self._lock:
            if not self._execution:
                self.start_execution()
            self._execution_steps[self._execution] += 1
            return self._execution_steps[self._execution]

    def _context(self, context):
        result = {
            key: value for key, value in (context or {}).items()
            if key in _CONTEXT_FIELDS and value is not None
        }
        if "workflow_run_id" not in result and self._workflow_run_id is not None:
            result["workflow_run_id"] = self._workflow_run_id
        if "workflow_run_id" in result:
            result["workflow_run_id"] = str(result["workflow_run_id"])
        return result

    def _execution_for(self, context):
        workflow_run_id = context.get("workflow_run_id")
        if workflow_run_id is not None or not self._execution:
            return self.start_execution(workflow_run_id)
        return self._execution

    def _agent_metrics(self, context):
        return self._by_agent.setdefault(context.get("agent_id") or "sin_agente", _metrics())

    def _write(self, record):
        event = {"ts": _timestamp(), **record}
        with self.jsonl_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")
        self.events.append(event)
        self._seen[(record["kind"], record["run_id"])] = event
        return deepcopy(event)

    @staticmethod
    def _tool_key(context, tool_call_id):
        return (
            context.get("workflow_run_id"), context.get("agent_id"),
            context.get("task_path"), context.get("attempt"), str(tool_call_id),
        )

    def record_llm(
        self, run_id, cost_usd, input_tokens=0, output_tokens=0,
        duration_s=None, model=None, tools=None, *, context=None, error=False,
        error_type=None, tool_calls=None, parent_run_id=None,
    ):
        """Registra un resultado o error del modelo, una vez por run_id."""
        with self._lock:
            run_id = str(run_id)
            if ("llm", run_id) in self._seen:
                return deepcopy(self._seen[("llm", run_id)])
            context = self._context(context)
            execution = self._execution_for(context)
            step = self.next_step()
            cost = _known_cost(cost_usd)
            duration = _known_cost(duration_s)
            input_tokens, output_tokens = _count(input_tokens), _count(output_tokens)
            calls = [dict(call) for call in (tool_calls or []) if isinstance(call, Mapping)]
            names = list(tools) if tools is not None else [call.get("name") for call in calls if call.get("name")]
            for metrics in (self._totals, self._agent_metrics(context)):
                metrics["llm_calls"] += 1
                metrics["llm_errors" if error else "llm_completed"] += 1
                metrics["calls_without_cost" if cost is None else "calls_with_cost"] += 1
                metrics["cost_usd"] += cost or 0.0
                metrics["input_tokens"] += input_tokens
                metrics["output_tokens"] += output_tokens
                metrics["duration_llm_s"] += duration or 0.0
            # Los nombres solos no prueban la relación. Un ID reutilizado en el
            # mismo ámbito es ambiguo y pierde la atribución todavía pendiente.
            if not error:
                for call in calls:
                    if not call.get("id"):
                        continue
                    key = self._tool_key(context, call["id"])
                    if key in self._known_tool_keys:
                        self._tool_sources.pop(key, None)
                        continue
                    self._known_tool_keys.add(key)
                    self._tool_sources[key] = {
                        "cost": (cost or 0.0) / len(calls), "step": step,
                        "source_llm_run_id": run_id,
                    }
            return self._write({
                "kind": "llm", "execution": execution, "step": step, "run_id": run_id,
                "parent_run_id": str(parent_run_id) if parent_run_id is not None else None,
                **context, "model": model, "cost_usd": cost, "cost_known": cost is not None,
                "input_tokens": input_tokens, "output_tokens": output_tokens,
                "duration_s": duration, "tools": names,
                "tool_calls": [{"id": c.get("id"), "name": c.get("name")} for c in calls],
                "error": bool(error), "error_type": error_type,
            })

    @staticmethod
    def _unattributed():
        return {"cost": 0.0, "step": None, "source_llm_run_id": None}

    def claim_tool_cost(self, run_id, *, tool_call_id=None, context=None):
        """Reserva solo el coste identificado por tool_call_id y su ámbito."""
        with self._lock:
            run_id = str(run_id)
            if run_id in self._tool_claims:
                return self._tool_claims[run_id]["cost"]
            pending = self._unattributed()
            if tool_call_id is not None:
                key = self._tool_key(self._context(context), tool_call_id)
                pending = self._tool_sources.pop(key, None) or pending
            self._tool_claims[run_id] = pending
            self._pending_tool_cost[run_id] = pending
            return pending["cost"]

    def release_tool_cost(self, run_id):
        with self._lock:
            run_id = str(run_id)
            pending = self._pending_tool_cost.pop(run_id, None)
            # Un callback terminal duplicado debe observar la misma atribución;
            # record_tool deduplica su escritura y evita sumarla dos veces.
            return dict(pending or self._tool_claims.get(run_id) or self._unattributed())

    def record_tool(
        self, run_id, name, cost_usd=0.0, duration_s=None, output_chars=0,
        output_tokens_est=0, error=False, *, context=None, kind="tool",
        tool_call_id=None, source_llm_run_id=None, source_step=None,
    ):
        """Separa herramientas operativas de las invocaciones de agentes."""
        if kind not in {"tool", "agent"}:
            raise ValueError("kind debe ser 'tool' o 'agent'.")
        with self._lock:
            run_id = str(run_id)
            if (kind, run_id) in self._seen:
                return deepcopy(self._seen[(kind, run_id)])
            context = self._context(context)
            execution = self._execution_for(context)
            cost, duration = _known_cost(cost_usd) or 0.0, _known_cost(duration_s)
            output_chars, output_tokens_est = _count(output_chars), _count(output_tokens_est)
            for metrics in (self._totals, self._agent_metrics(context)):
                metrics[f"{kind}_calls"] += 1
                metrics[f"{kind}_errors"] += int(bool(error))
                metrics[f"duration_{kind}_s"] += duration or 0.0
                metrics["attributed_cost_usd"] += cost
                if kind == "tool":
                    metrics["tool_output_chars"] += output_chars
                    metrics["tool_output_tokens_est"] += output_tokens_est
            if kind == "tool":
                stats = self._by_tool.setdefault(name, {
                    "calls": 0, "errors": 0, "cost_usd": 0.0, "duration_s": 0.0,
                    "output_chars": 0, "output_tokens_est": 0,
                })
                stats["calls"] += 1
                stats["errors"] += int(bool(error))
                stats["cost_usd"] += cost
                stats["duration_s"] += duration or 0.0
                stats["output_chars"] += output_chars
                stats["output_tokens_est"] += output_tokens_est
            return self._write({
                "kind": kind, "execution": execution, "step": source_step,
                "name": name, "run_id": run_id, **context, "cost_usd": cost,
                "duration_s": duration, "output_chars": output_chars,
                "output_tokens_est": output_tokens_est, "error": bool(error),
                "tool_call_id": str(tool_call_id) if tool_call_id is not None else None,
                "source_llm_run_id": str(source_llm_run_id) if source_llm_run_id is not None else None,
                "source_step": source_step,
            })

    @staticmethod
    def _rounded(metrics):
        return {key: round(value, 10 if "cost" in key else 2) if isinstance(value, float) else value
                for key, value in metrics.items()}

    def totals(self):
        with self._lock:
            totals = self._rounded(self._totals)
            totals["unattributed_cost_usd"] = round(self._totals["cost_usd"] - self._totals["attributed_cost_usd"], 10)
            totals["wall_duration_s"] = round(time.perf_counter() - self._started_at, 2) if self._started_at is not None else 0.0
            return totals

    def by_tool(self):
        with self._lock:
            return {
                name: {**self._rounded(stats), "avg_duration_s": round(stats["duration_s"] / stats["calls"], 2)}
                for name, stats in sorted(self._by_tool.items(), key=lambda item: (-item[1]["cost_usd"], item[0]))
            }

    def by_agent(self):
        with self._lock:
            return {name: self._rounded(stats) for name, stats in sorted(self._by_agent.items())}

    def summary(self):
        with self._lock:
            return {"totals": self.totals(), "by_agent": self.by_agent(), "by_tool": self.by_tool()}

    def format_summary(self):
        snapshot = self.summary()
        totals = snapshot["totals"]
        lines = [
            "", "RESUMEN DE LLAMADAS Y COSTES",
            f"Ejecuciones: {totals['executions']}",
            f"Modelo: {totals['llm_calls']} llamadas · {totals['llm_completed']} completadas · {totals['llm_errors']} fallidas",
            f"Coste conocido: {totals['cost_usd']:.8f} USD",
            f"Cobertura de coste: {totals['calls_with_cost']}/{totals['llm_calls']} llamadas · {totals['calls_without_cost']} sin coste informado",
            f"Tokens informados: {totals['input_tokens']} entrada / {totals['output_tokens']} salida",
            f"Herramientas: {totals['tool_calls']} llamadas · {totals['tool_errors']} errores",
            f"Invocaciones de agentes: {totals['agent_calls']} · {totals['agent_errors']} errores",
            f"Tiempo transcurrido: {totals['wall_duration_s']} s · tiempo LLM acumulado: {totals['duration_llm_s']} s",
        ]
        if snapshot["by_agent"]:
            lines.append("Por agente:")
            for name, stats in snapshot["by_agent"].items():
                lines.append(
                    f"  {name}: {stats['llm_calls']} llamadas LLM ({stats['llm_errors']} fallidas) · "
                    f"{stats['cost_usd']:.8f} USD conocidos · {stats['calls_without_cost']} sin coste · "
                    f"{stats['input_tokens']}/{stats['output_tokens']} tokens entrada/salida · "
                    f"{stats['tool_calls']} herramientas ({stats['tool_errors']} errores)"
                )
        if snapshot["by_tool"]:
            lines.append("Por herramienta (coste LLM atribuido, incluido en el coste conocido):")
            for name, stats in snapshot["by_tool"].items():
                lines.append(
                    f"  {name}: {stats['calls']} llamadas · {stats['errors']} errores · "
                    f"{stats['cost_usd']:.8f} USD atribuidos · {stats['duration_s']} s acumulados"
                )
        return "\n".join(lines) + "\n"
