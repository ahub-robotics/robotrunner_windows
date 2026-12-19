"""Consola de depuración: comandos pequeños y estado visible."""

from __future__ import annotations

import cmd
import json
import pdb
import shlex
from typing import Any, Callable

from .engine import WorkflowExecutor


class DebugConsole(cmd.Cmd):
    intro = (
        "\nDepurador RPA. Enter/s: siguiente | c: continuar | task: ver tarea\n"
        "inputs | outputs [id] | state | stack | history | break <id> | help | q: salir y guardar"
    )
    prompt = "rpa> "

    def __init__(self, executor: WorkflowExecutor, **kwargs: Any):
        super().__init__(**kwargs)
        self.executor = executor
        self.breakpoints: set[str] = set()
        self._last_breakpoint: str | None = None

    @staticmethod
    def _print(value: Any) -> None:
        print(json.dumps(value, ensure_ascii=False, indent=2, default=str))

    def _show(self, view: dict[str, Any]) -> None:
        print(f"\nEstado: {view['status']} | ejecución: {view['run_id']}")
        task = view.get("next_task") or {}
        if task.get("task_id"):
            print(f"Siguiente: {task['task_path']} [{task['kind']}] {task['title']}")
        if view.get("error"):
            print(f"ERROR: {view['error'].get('type')}: {view['error'].get('message')}")
            print("Inspecciona datos; retry reintenta, pm abre el error en pdb.")
        if view["status"] in {"waiting", "blocked"} and view.get("wait"):
            self._print(view["wait"])
            print("respond <JSON> para respuesta humana; event <JSON> / poll para eventos.")

    def _perform(self, action: Callable[[], dict[str, Any]]) -> None:
        try:
            self._show(action())
        except KeyboardInterrupt:
            print("\nInterrumpido. Inspecciona el efecto de la operación antes de repetirla.")
        except Exception as exc:
            print(f"{type(exc).__name__}: {exc}")

    def emptyline(self) -> None:
        self.do_step("")

    def do_step(self, arg: str) -> None:
        """step / s / Enter: ejecutar una tarea o entrar en un control."""
        self._last_breakpoint = None
        self._perform(self.executor.step)

    do_s = do_step
    do_n = do_step

    def do_continue(self, arg: str) -> None:
        """continue / c: avanzar hasta fin, breakpoint, error o espera."""
        def action() -> dict[str, Any]:
            result = self.executor.run(
                breakpoints=self.breakpoints,
                skip_breakpoint_path=self._last_breakpoint,
            )
            self._last_breakpoint = (
                (result.get("next_task") or {}).get("task_path")
                if result["status"] == "paused" else None
            )
            return result
        self._perform(action)

    do_c = do_continue

    def do_task(self, arg: str) -> None:
        """task: ver instrucción, entradas resueltas, agente y criterio esperado."""
        self._print(self.executor.inspect()["next_task"])

    do_t = do_task

    def do_inputs(self, arg: str) -> None:
        """inputs: mostrar las entradas resueltas de la siguiente tarea."""
        self._print((self.executor.inspect()["next_task"] or {}).get("inputs"))

    do_i = do_inputs

    def do_outputs(self, arg: str) -> None:
        """outputs [task_id]: resultados visibles en el ámbito actual."""
        view = self.executor.inspect()
        values = view["visible_outputs"]
        key = arg.strip()
        if key and key not in values:
            print("Ese ID no tiene resultado visible en este ámbito.")
        else:
            self._print(values[key] if key else values)

    do_o = do_outputs

    @staticmethod
    def _stack_summary(view: dict[str, Any]) -> list[dict[str, Any]]:
        summary = []
        for depth, frame in enumerate(view["stack"]):
            if frame["kind"] == "loop":
                summary.append({
                    "depth": depth, "kind": "loop", "path": frame["task_path"],
                    "index": frame["index"], "total": len(frame["collection"]),
                    "processed_count": len(frame["results"]),
                })
            else:
                position = frame["position"]
                summary.append({
                    "depth": depth, "kind": frame["completion"]["kind"],
                    "path": frame["path"], "position": position,
                    "next_id": frame["ids"][position] if position < len(frame["ids"]) else None,
                    "local_outputs": frame["owned"], "item_aliases": list(frame["items"]),
                })
        return summary

    def do_stack(self, arg: str) -> None:
        """stack: ver secuencias, bucles y ramas activas, con sus cursores."""
        self._print(self._stack_summary(self.executor.inspect()))

    def do_state(self, arg: str) -> None:
        """state: estado, elemento actual, resultados disponibles y espera."""
        view = self.executor.inspect()
        self._print({
            "status": view["status"], "run_id": view["run_id"],
            "next_task": view["next_task"],
            "items": view["items"],
            "available_outputs": list(view["visible_outputs"]),
            "stack": self._stack_summary(view),
            "wait": view["wait"], "error": view["error"],
        })

    def do_history(self, arg: str) -> None:
        """history: últimas 20 tareas terminadas; no confunde intentos con éxito."""
        for item in self.executor.inspect()["history"][-20:]:
            print(f"{item['task_path']} | {item['status']} | "
                  f"{item['validation']} | {self.executor.log.preview(item['output'])}")

    def do_break(self, arg: str) -> None:
        """break [task_id]: añadir breakpoint o listar los existentes."""
        key = arg.strip()
        if not key:
            self._print(sorted(self.breakpoints))
        elif key not in self.executor.tasks:
            print(f"No existe la tarea {key!r}.")
        else:
            self.breakpoints.add(key)
            print(f"Breakpoint antes de {key}, en cada iteración donde aparezca.")

    do_b = do_break

    def do_unbreak(self, arg: str) -> None:
        """unbreak task_id: eliminar un breakpoint."""
        self.breakpoints.discard(arg.strip())

    def do_respond(self, arg: str) -> None:
        """respond {"approved": true}: entregar JSON a la espera humana."""
        self._perform(lambda: self.executor.respond(json.loads(arg)))

    def do_event(self, arg: str) -> None:
        """event {"source":"...","name":"...","payload":{...}}: publicar y comprobar."""
        def action() -> dict[str, Any]:
            event = json.loads(arg)
            identifier = self.executor.publish_event(
                event["source"], event["name"], event["payload"],
                event_id=event.get("event_id"), run_id=event.get("run_id"),
            )
            print(f"Evento registrado: {identifier}")
            return self.executor.poll()
        self._perform(action)

    def do_poll(self, arg: str) -> None:
        """poll: comprobar buzón y plazo de la espera, sin quedarse bloqueado."""
        self._perform(self.executor.poll)

    def do_retry(self, arg: str) -> None:
        """retry [discard-event]: reintentar; opcionalmente descartar un evento rechazado."""
        if arg.strip() not in {"", "discard-event"}:
            print("Uso: retry o retry discard-event")
            return
        self._perform(lambda: self.executor.retry(discard_event=arg.strip() == "discard-event"))

    def do_repair_schema(self, arg: str) -> None:
        """repair_schema <plan.json>: corregir sólo el contrato de la tarea fallida; no reintenta."""
        from .schema_recovery import repair_failed_output_schema

        try:
            paths = shlex.split(arg)
            if len(paths) != 1:
                raise ValueError('Uso: repair_schema "/ruta/plan.corregido.json"')
            current = self.executor._state().get("current") or {}
            if not current.get("task_id"):
                raise ValueError("No hay una tarea fallida actual que reparar.")
            self._print(repair_failed_output_schema(
                self.executor, current["task_id"], paths[0],
                expected_run_id=self.executor.run_id,
            ))
            print("Contrato corregido. La ejecución sigue detenida; retry reintenta la tarea.")
        except Exception as exc:
            print(f"{type(exc).__name__}: {exc}")

    def do_debug(self, arg: str) -> None:
        """debug: entrar en pdb dentro de execute antes de la próxima tarea."""
        self.executor.debug_next = True
        self._perform(self.executor.step)

    def do_pm(self, arg: str) -> None:
        """pm: pdb post mortem del último error ocurrido en este proceso."""
        error = self.executor.last_exception
        if error is None or error.__traceback__ is None:
            print("No hay traceback vivo. Consulta execution.log si reiniciaste el proceso.")
        else:
            pdb.post_mortem(error.__traceback__)

    def do_abort(self, arg: str) -> None:
        """abort: marcar la ejecución detenida, sin deshacer operaciones externas."""
        self._perform(self.executor.abort)

    def do_quit(self, arg: str) -> bool:
        """q / quit: salir; el checkpoint permite continuar al abrir la misma carpeta."""
        print("Sesión cerrada. El punto de continuación queda guardado.")
        return True

    do_q = do_quit
    do_EOF = do_quit
