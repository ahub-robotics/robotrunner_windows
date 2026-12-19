#!/usr/bin/env python3
"""Run the OCR reference workflow in isolated Chrome, preserving its started state.

This opt-in acceptance check starts and submits the public OCR challenge using
fresh data and a new work directory. It never uses a personal browser profile.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestration.executor import WorkflowExecutor
from orchestration.workflows.ocr_challenge import OcrChallengeRuntime, build_plan, decoded
from scripts.isolated_browser import isolated_browser
from toolset.document.executor import DocumentExecutor
from toolset.system.executor import SystemExecutor


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path,
                        default=ROOT / "runs" / ("ocr-state-verification-" + uuid4().hex[:8]))
    args = parser.parse_args(argv)
    folder = args.output_dir.resolve()
    if folder.exists() and any(folder.iterdir()):
        parser.error("Use a new output directory")
    folder.mkdir(parents=True, exist_ok=True)
    report = {"ok": False, "directory": str(folder), "execution": "reference_tools_without_llm"}
    system = SystemExecutor(base_dir=folder)
    document = DocumentExecutor(base_dir=folder)
    try:
        with isolated_browser(timeout=30) as browser:
            runtime = OcrChallengeRuntime(browser, system, document, folder / "artifacts", timeout=30)
            registry = runtime.registry()
            with WorkflowExecutor(build_plan(registry), registry, directory=folder / "workflow") as executor:
                state = executor.run()
            report.update(status=state.get("status"), result=state.get("results", {}).get("upload_and_verify"),
                          observed_rows=len(runtime.state.get("table_rows", [])),
                          csv=runtime.state.get("validated_csv"), error=state.get("error"))
            report["screenshot"] = decoded(browser.run(["screenshot", str(folder / "final.png"), "--full"]))
            report["ok"] = state.get("status") == "completed" and report["result"].get("success") is True
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        document.close()
        system.close()
    (folder / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
