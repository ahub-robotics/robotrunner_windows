"""Repite los casos del plan de pruebas para medir su estabilidad.

Uso:
    .venv/bin/python tests/run_plan_repeats.py 3            # todos los casos, 3 veces
    .venv/bin/python tests/run_plan_repeats.py 3 N1 F1      # solo esos casos

Cada ejecución corre en su propio proceso (tests/run_plan_case.py) con un límite
de tiempo y su propia carpeta de salida, tests/outputs/plan_runs/<serie>-<caso>-r<n>/
(variable RPA_PLAN_OUT): series en paralelo no se pisan y no hace falta archivar.
Los resultados se añaden a tests/reports/plan_repeats.jsonl.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNS_OUT = ROOT / "tests" / "outputs" / "plan_runs"
RESULTS = ROOT / "tests" / "reports" / "plan_results.jsonl"
REPEATS = ROOT / "tests" / "reports" / "plan_repeats.jsonl"
LOGS = ROOT / "tests" / "runs" / "_logs"
ORDER = ["N1", "N2", "N3", "N4", "F1", "F2", "F3", "F4", "F5",
         "S1", "S2", "S3", "S4", "D1", "D2", "D3", "D4", "E1",
         "P1", "Q1", "W1"]
TIMEOUT_SECONDS = 1800


def last_result_line() -> int:
    return sum(1 for _ in RESULTS.open(encoding="utf-8")) if RESULTS.exists() else 0


def run_once(case_id: str, repetition: int, series: str) -> dict:
    label = f"{series}-{case_id}-r{repetition}"
    outputs = RUNS_OUT / label
    outputs.mkdir(parents=True, exist_ok=True)
    before = last_result_line()
    LOGS.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    with (LOGS / f"{label}.out").open("w", encoding="utf-8") as log:
        try:
            completed = subprocess.run(
                [sys.executable, str(ROOT / "tests" / "run_plan_case.py"), case_id],
                cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, timeout=TIMEOUT_SECONDS,
                env={**os.environ, "RPA_PLAN_OUT": str(outputs)})
            exit_code = completed.returncode
        except subprocess.TimeoutExpired:
            exit_code = None
    # Otro proceso puede añadir líneas a la vez: se toma la de este caso y esta carpeta.
    lines = RESULTS.read_text(encoding="utf-8").splitlines() if RESULTS.exists() else []
    result = {}
    for line in reversed(lines[before:]):
        candidate = json.loads(line)
        if candidate.get("case") == case_id and candidate.get("outputs_dir") in (
                str(outputs.relative_to(ROOT)), str(outputs)):
            result = candidate
            break
    entry = {
        "series": series, "case": case_id, "repetition": repetition,
        "status": result.get("status", "timeout" if exit_code is None else "no_result"),
        "seconds": result.get("seconds", round(time.monotonic() - started, 1)),
        "cost_usd": result.get("cost_usd"), "run_dir": result.get("run_dir"),
        "error": result.get("error"), "log": str((LOGS / f"{label}.out").relative_to(ROOT)),
        "outputs_dir": str(outputs.relative_to(ROOT)),
    }
    with REPEATS.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    print(f"{label}: {entry['status']} · {entry['seconds']} s · {entry['cost_usd']} USD", flush=True)
    return entry


def main(argv: list[str]) -> None:
    repetitions = int(argv[0]) if argv else 3
    cases = argv[1:] or ORDER
    series = datetime.now().strftime("%Y%m%d-%H%M")
    for repetition in range(1, repetitions + 1):
        for case_id in cases:
            run_once(case_id, repetition, series)


if __name__ == "__main__":
    main(sys.argv[1:])
