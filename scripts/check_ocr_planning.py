#!/usr/bin/env python3
"""Check the actual OCR planner without executing browser or specialist tasks.

This opt-in check calls the configured planner model. --replay-run starts with
the first rejected draft from that run and spends only its correction budget.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
from pathlib import Path
import runpy
import sys
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ["RPA_CHROME_AUTOLAUNCH"] = "0"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay-run", type=Path)
    args = parser.parse_args()
    run_id = "planner-patch-" + ("replay-" if args.replay_run else "fresh-") + uuid4().hex[:8]
    directory = ROOT / "runs" / run_id
    directory.mkdir(parents=True)
    report = {"ok": False, "run_id": run_id, "planning_only": True,
              "browser_commands_executed": 0, "directory": str(directory)}

    from toolset.browser import executor, runtime_executor

    def forbid_browser(*_args, **_kwargs):
        raise AssertionError("Planning verification must not execute browser commands")

    executor.BrowserExecutor.run = forbid_browser
    runtime_executor.BrowserExecutor.run = forbid_browser

    from langchain.agents.structured_output import StructuredOutputValidationError
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from pydantic import ValidationError
    from orchestration.executor.entry import validar_plan
    from services.logger import AgentLogger

    runner = ROOT / "tests" / "rpa_challenge_ocr.py"
    namespace = runpy.run_path(str(runner))  # imports/configuration only, never main()
    tree = ast.parse(runner.read_text())
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
    assignments = {target.id: node for node in function.body if isinstance(node, ast.Assign)
                   for target in node.targets if isinstance(target, ast.Name)}
    request = ast.literal_eval(assignments["request"].value)
    logger = AgentLogger(jsonl_path=directory / "cost.jsonl", workflow_run_id=run_id)
    settings = {"agent_logger": logger, "execution_run_id": run_id, "execution_directory": directory}
    exec(compile(ast.Module(body=[assignments["config"]], type_ignores=[]), str(runner), "exec"), settings)
    config = settings["config"]
    report["planner_settings"] = config["configurable"]["models"]["planner"]
    report["max_validation_retries"] = config["configurable"]["planner"]["max_validation_retries"]
    (directory / "request.txt").write_text(request)
    planner = namespace["planner"]
    payload = {"messages": [*namespace["messages"], HumanMessage(content=request)]}
    started = time.monotonic()
    print(f"Planning check: {directory}", flush=True)
    try:
        if args.replay_run:
            diagnostics = args.replay_run / "planner_attempts.jsonl"
            records = [json.loads(line) for line in diagnostics.read_text().splitlines()]
            rejection = next(record for record in records if record.get("status") == "validation_error")
            draft = rejection["proposals"][0]["args"]
            report["source_diagnostic"] = str(diagnostics.resolve())
            (directory / "prior_rejected_plan.json").write_text(json.dumps(draft, ensure_ascii=False, indent=2))
            graph, session, payload, invocation_config = planner._prepare(payload, config)
            message = AIMessage(content="", tool_calls=[{
                "name": planner.plan_model.__name__, "args": draft, "id": "replayed-draft", "type": "tool_call"}])
            try:
                planner.plan_model.model_validate(draft)
            except ValidationError as exc:
                feedback = session.handle_error(StructuredOutputValidationError(
                    planner.plan_model.__name__, exc, message))
            else:
                raise AssertionError("The replay draft must be invalid under the current contract")
            (directory / "feedback.txt").write_text(feedback)
            payload["messages"].extend([message, ToolMessage(
                content=feedback, tool_call_id="replayed-draft", name=planner.plan_model.__name__)])
            try:
                result = session.finish(graph.invoke(payload, config=invocation_config))
            except Exception as exc:
                session.register_runtime_error(exc)
                raise
        else:
            result = planner.invoke(payload, config=config)
        plan = result["structured_response"]
        registry = namespace["crear_registro"](namespace["crear_agentes"](config))
        validar_plan(plan, registry)
        (directory / "plan.json").write_text(plan.model_dump_json(indent=2))
        report.update(ok=not plan.blockers, plan_accepted=True, blockers=plan.blockers,
                      execution_registry_validated=True,
                      scope="Plan schema and references only; business semantics and workflow execution require separate verification")
    except Exception as exc:
        report.update(error=f"{type(exc).__name__}: {exc}")
    finally:
        report["elapsed_seconds"] = round(time.monotonic() - started, 3)
        (directory / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
        namespace["close_system_runtimes"]()
        namespace["close_document_runtimes"]()
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
