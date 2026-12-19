"""OCR challenge reference workflow using the same tools exposed to agents.

Website-specific selectors and invoice layout rules live here, not in generic
browser/document/system tools. FunctionAgent adapters make the acceptance run
reproducible without an LLM subscription; DocumentAgent is independently exposed
to the normal planner for natural-language workflows.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import time
from urllib.parse import urljoin, urlsplit

from models.Plan import build_plan_model
from orchestration.executor import AgentRegistry, FunctionAgent
from toolset.system.common import atomic_output


URL = "https://rpachallengeocr.azurewebsites.net/"
COLUMNS = ["ID", "DueDate", "InvoiceNo", "InvoiceDate", "CompanyName", "TotalDue"]
DATE_FORMAT = "%d-%m-%Y"


def decoded(raw):
    value = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(value, dict):
        raise ValueError("Tool did not return a JSON object")
    if value.get("output_complete") is False or value.get("truncated"):
        raise ValueError("Incomplete tool output")
    if value.get("ok") is False or value.get("success") is False:
        raise RuntimeError(str(value.get("error") or value.get("stderr") or value))
    if "stdout" in value:
        return decoded(value["stdout"])
    if value.get("_rpa_output", {}).get("complete") is False:
        raise ValueError("Incomplete tool metadata")
    return value.get("data", value)


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def schema(kind="object", **properties):
    return {"type": kind, "properties": [{"name": name, "schema": definition}
                                            for name, definition in properties.items()]}


def array(items):
    return {"type": "array", "items": items}


def reference(key, path="", source="task"):
    return {"source": source, "key": key, "path": path}


def task(name, agent, instruction, result_schema, **inputs):
    return {"kind": "simple", "id": name, "title": name.replace("_", " "),
            "agent": agent, "instructions": instruction,
            "expected_results": "Verified data under the declared contract; fail on missing or ambiguous evidence.",
            "inputs": [{"name": key, "source": value} for key, value in inputs.items()],
            "output_type": result_schema["type"], "output_schema": result_schema}


ROW_SCHEMA = schema(position=schema("integer"), id=schema("string"),
                    due_date=schema("string"), invoice_url=schema("string"))


def build_plan(registry):
    """Explicit inputs, ordered transactions and a mandatory final validation."""
    tasks = [
        task("inspect_site", "browser", "Observe the OCR challenge and its template/sample links before START.",
             schema(template_url=schema("string"), sample_urls=array(schema("string")))),
        task("prepare_contract", "system", "Download the observed CSV and samples; inspect exact format and freeze today's date in the configured timezone.",
             schema(template_path=schema("string"), samples=array(schema("string")), reference_date=schema("string")),
             site=reference("inspect_site")),
        task("check_sample_ocr", "document", "Verify OCR and extraction of all four invoice fields on both observed sample layouts before starting.",
             schema(ready=schema("boolean")), contract=reference("prepare_contract")),
        task("start_and_collect", "browser", "Start once, wait for the regenerated table, read every page retaining original position, ID, due date and invoice link, and finish on the last page.",
             array(ROW_SCHEMA), calibration=reference("check_sample_ocr")),
        {"kind": "loop", "id": "invoices", "title": "Process every observed invoice in order",
         "instructions": "Download every invoice; extract only eligible invoices. Preserve one result per table ID.",
         "expected_results": "All rows processed without missing or duplicate eligible invoices.",
         "inputs": [], "get_transactions": [], "collection": reference("start_and_collect"),
         "item_name": "invoice", "max_items": None,
         "body": [
             task("download_invoice", "system", "Download the observed invoice URL to a unique local file and compare its due date with the fixed reference date.",
                  schema(path=schema("string"), sha256=schema("string"), is_due=schema("boolean")),
                  row=reference("invoice", source="item"), contract=reference("prepare_contract")),
             {"kind": "conditional", "id": "if_due", "title": "Extract only due invoices",
              "instructions": "Future invoices are excluded from the result CSV.", "expected_results": "Verified eligible record or explicit future-date exclusion.",
              "inputs": [], "mode": "if", "condition": {"mode": "all", "predicates": [
                  {"left": reference("download_invoice", "/is_due"), "operator": "eq", "right": True}]},
              "selector": None, "default_case": None, "cases": [
                  {"value": True, "tasks": [
                      task("extract_invoice", "document", "OCR the downloaded file; extract invoice number, date, issuer and total with source evidence. Reject missing or ambiguous fields.",
                           schema(values=schema(), sha256=schema("string")),
                           artifact=reference("download_invoice")),
                      task("normalize_record", "system", "Normalize dates and Decimal amounts to the inspected CSV contract. Keep identifiers as text and verify the OCR source hash.",
                           schema(id=schema("string"), position=schema("integer"), cells=array(schema("string"))),
                           row=reference("invoice", source="item"), artifact=reference("download_invoice"),
                           extracted=reference("extract_invoice")),
                  ], "result": reference("normalize_record")},
                  {"value": False, "tasks": [], "result": None},
              ]},
         ]},
        task("build_validated_csv", "system", "Reconcile all loop results with the entire observed table, require zero failures and every eligible ID exactly once in original order, write and validate the exact CSV contract.",
             schema(path=schema("string"), sha256=schema("string"), row_count=schema("integer"), validated=schema("boolean")),
             transactions=reference("invoices"), rows=reference("start_and_collect"), contract=reference("prepare_contract")),
        task("upload_and_verify", "browser", "Check the validated CSV hash, upload once on the final table page (upload automatically submits) and observe the site's success or failure. Never resubmit an ambiguous result.",
             schema(success=schema("boolean"), message=schema("string"), csv_path=schema("string")),
             artifact=reference("build_validated_csv")),
    ]
    return build_plan_model(registry, require_output_schema=True).model_validate({
        "objective": "Complete the OCR challenge using actual invoice images and an exactly formatted, complete CSV.",
        "tasks": tasks, "responsibilities": [], "blockers": [],
    })


class OcrChallengeRuntime:
    def __init__(self, browser, system, document, directory, *, url=URL, timezone="UTC", timeout=45):
        self.browser, self.system, self.document = browser, system, document
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.url, self.timezone, self.timeout = url, timezone, timeout
        self.browser_tools = {tool.name: tool for tool in browser.tools}
        self.state_path = self.directory / "scenario_state.json"
        self.state = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}

    def _save(self):
        with atomic_output(self.state_path, overwrite=self.state_path.exists()) as temporary:
            temporary.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")

    def registry(self):
        registry = AgentRegistry()
        for agent_id in ("browser", "system", "document"):
            registry.register(agent_id, FunctionAgent(self.invoke), f"Reference OCR workflow adapter using {agent_id} tools")
        return registry

    def invoke(self, call, config):
        result = getattr(self, call.task_id)(**call.inputs)
        with atomic_output(self.directory / f"last_{call.task_id}.json", overwrite=True) as temporary:
            temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return result

    def _cli(self, *args):
        return decoded(self.browser.run(list(args)))

    def _tool(self, name, **kwargs):
        return decoded(self.browser_tools[name].invoke(kwargs))

    def _system(self, name, **kwargs):
        return decoded(self.system.run(name, **kwargs))

    def _document(self, name, **kwargs):
        return decoded(self.document.run(name, **kwargs))

    def _wait(self, observe, description):
        deadline = time.monotonic() + self.timeout
        last_error = None
        while time.monotonic() < deadline:
            try:
                result = observe()
                if result:
                    return result
            except (RuntimeError, ValueError) as exc:
                last_error = str(exc)
            time.sleep(.2)
        raise TimeoutError(f"{description}: {last_error or 'condition not observed'}")

    def inspect_site(self):
        self._cli("open", self.url)
        # The site's Bootstrap sidebar (including START) is hidden at narrow
        # viewports. Use the supported viewport setting, not a DOM/style bypass.
        self._cli("set", "viewport", "1440", "1100")
        self._cli("wait", "#start")
        self._cli("snapshot")  # selectors/labels must exist in the rendered challenge
        links = []
        for suffix in ("example.csv", "sample1.jpg", "sample2.jpg"):
            value = self._cli("get", "attr", f'a[href$="{suffix}"]', "href").get("value")
            if not isinstance(value, str) or not value:
                raise ValueError(f"Missing observed reference link: {suffix}")
            links.append(urljoin(self.url, value))
        endpoint = self._cli("get", "cdp-url").get("cdpUrl")
        if self.state.get("browser_endpoint") not in (None, endpoint):
            raise ValueError("This run belongs to another browser session; use a new run directory")
        self.state["browser_endpoint"] = endpoint
        self._save()
        return {"template_url": links[0], "sample_urls": links[1:]}

    def _download(self, url, name):
        cache = self.state.setdefault("downloads", {})
        target = self.directory / name
        record = cache.get(name)
        if record:
            if record["url"] != url or not target.is_file() or digest(target) != record["sha256"]:
                raise ValueError("Cached download changed or belongs to another source")
            return {key: record[key] for key in ("path", "sha256", "bytes")}
        target.parent.mkdir(parents=True, exist_ok=True)
        result = self._system("system_download_file", url=url, path=str(target), timeout=60,
                              max_bytes=20 * 1024 * 1024, follow_redirects=True)
        cache[name] = {**result, "url": url}
        self._save()
        return result

    def prepare_contract(self, site):
        template = self._download(site["template_url"], "reference/example.csv")
        dialect = self._system("system_inspect_csv", path=template["path"])
        if dialect["columns"] != COLUMNS:
            raise ValueError(f"The challenge CSV contract changed: {dialect['columns']}")
        samples = [self._download(url, f"reference/sample{index + 1}.jpg")["path"]
                   for index, url in enumerate(site["sample_urls"])]
        if "reference_date" not in self.state:
            clock = self._system("system_get_clock", timezone=self.timezone)
            self.state["reference_date"] = clock["iso"][:10]
            self._save()
        return {"template_path": template["path"], "samples": samples,
                "reference_date": self.state["reference_date"], "dialect": dialect}

    def _extract(self, path):
        ocr = self._document("document_ocr", path=path, language="eng", pages=[1], psm=3)
        page = ocr["pages"][0]
        fields = [
            {"name": "invoice_number", "pattern": r"(?:Invoice\s*)?#\s*(\d+)"},
            {"name": "invoice_date", "pattern": r"\b((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2},\s+\d{4}|\d{4}-\d{2}-\d{2})\b"},
            {"name": "company_name", "pattern": r"(?m)^([^\n]+)$", "occurrence": 0,
             "region": {"left": 0, "top": 0, "width": int(page["width"] * .55), "height": int(page["height"] * .22)}},
            # Both observed layouts use a dot and exactly two decimal places.
            # Tesseract can read a table ruling as a trailing comma; keep that
            # punctuation outside the amount capture, without changing digits.
            {"name": "total_due", "pattern": r"(?m)^\s*(?:Balance\s+Due|Total(?:\s+Due)?)\s*:?\s*[$€]?\s*([0-9]+(?:,[0-9]{3})*\.[0-9]{2}),?\s*$"},
        ]
        extracted = self._document("document_extract_fields", document_id=ocr["document_id"], fields=fields)
        if extracted.get("valid") is not True:
            raise ValueError(f"Unverified invoice fields: {extracted.get('issues')}")
        return {"values": extracted["values"], "sha256": ocr["sha256"],
                "evidence": extracted["evidence"], "document_id": ocr["document_id"]}

    def check_sample_ocr(self, contract):
        samples = [self._extract(path) for path in contract["samples"]]
        for sample in samples:
            self._normalized_fields(sample["values"])
        return {"ready": True, "samples": samples}

    def _table(self):
        data = self._tool("browser_read_table", selector="#tableSandbox", limit=100)
        if data["next_offset"] is not None:
            raise ValueError("Unexpectedly large DOM page; refuse partial table data")
        if not data["rows"]:
            return None
        rows = []
        for row in data["rows"]:
            cells = row["cells"]
            if len(cells) != 4 or not cells[0]["text"].isdigit() or len(cells[3]["links"]) != 1:
                raise ValueError("Unexpected challenge table structure")
            rows.append({"position": int(cells[0]["text"]), "id": cells[1]["text"],
                         "due_date": cells[2]["text"], "invoice_url": cells[3]["links"][0]["href"]})
        return rows

    def start_and_collect(self, calibration):
        if calibration.get("ready") is not True:
            raise ValueError("OCR samples were not verified")
        if self.state.get("table_rows"):
            self._tool("browser_check_state", guard_id=self.state["guard_id"])
            return self.state["table_rows"]
        if self.state.get("start_dispatched"):
            raise RuntimeError("START was already dispatched without a completed collection; inspect this session before restarting")
        baseline = self._wait(self._table, "Initial table")
        self.state["start_dispatched"] = True
        self._save()
        self._cli("click", "#start")
        def regenerated():
            rows = self._table()
            return rows if rows and rows != baseline else None
        current = self._wait(regenerated, "Regenerated table after START")
        protection = self._tool("browser_protect_state", checks=[{"selector": "#start", "text": "In Progress"}])
        self.state["guard_id"] = protection["guard_id"]
        self._save()
        rows, seen = [], set()
        for _ in range(1000):  # explicit operational guard, never a successful truncated result
            for row in current:
                if not row["id"] or row["id"] in seen or row["position"] != len(rows) + 1:
                    raise ValueError("Table rows repeat or have gaps in their original order")
                seen.add(row["id"])
                rows.append(row)
            classes = self._cli("get", "attr", "#tableSandbox_next", "class").get("value", "")
            if "disabled" in classes.split():
                self.state["table_rows"] = rows
                self.state["last_page_rows"] = current
                self._save()
                return rows
            previous = current
            self._cli("click", "#tableSandbox_next")
            def advanced():
                batch = self._table()
                return batch if batch and batch != previous else None
            current = self._wait(advanced, "Next table page")
        raise RuntimeError("Table exceeded the explicit page safety limit")

    def download_invoice(self, row, contract):
        self._tool("browser_check_state", guard_id=self.state["guard_id"])
        extension = Path(urlsplit(row["invoice_url"]).path).suffix.lower()
        if extension not in {".jpg", ".jpeg", ".png", ".pdf"}:
            raise ValueError("Unsupported observed invoice extension")
        key = hashlib.sha256(row["id"].encode()).hexdigest()[:24]
        artifact = self._download(row["invoice_url"], f"invoices/{row['position']:04d}-{key}{extension}")
        due = self._system("system_compare_dates", value=row["due_date"], reference=contract["reference_date"],
                           input_formats=[DATE_FORMAT])
        return {**artifact, "is_due": due["is_due"]}

    def extract_invoice(self, artifact):
        if digest(artifact["path"]) != artifact["sha256"]:
            raise ValueError("Downloaded invoice changed before OCR")
        return self._extract(artifact["path"])

    def _normalized_fields(self, values):
        if any(not isinstance(values.get(key), str) or not values[key].strip() for key in
               ("invoice_number", "invoice_date", "company_name", "total_due")):
            raise ValueError("Missing invoice fields")
        date = self._system("system_normalize_date", value=values["invoice_date"],
                            input_formats=["%b %d, %Y", "%Y-%m-%d"], output_format=DATE_FORMAT)["value"]
        total = self._system("system_normalize_decimal", value=values["total_due"],
                             decimal_separator=".", group_separator=",", scale=2)["value"]
        return [values["invoice_number"], date, values["company_name"].strip(), total]

    def normalize_record(self, row, artifact, extracted):
        if extracted["sha256"] != artifact["sha256"]:
            raise ValueError("OCR evidence belongs to another invoice")
        due = self._system("system_normalize_date", value=row["due_date"], input_formats=[DATE_FORMAT],
                           output_format=DATE_FORMAT)["value"]
        return {"id": row["id"], "position": row["position"],
                "cells": [row["id"], due, *self._normalized_fields(extracted["values"])]}

    def build_validated_csv(self, transactions, rows, contract):
        if (transactions["failed_count"] or len(transactions["items"]) != len(rows)
                or transactions["processed_count"] != len(rows)):
            raise ValueError("Cannot upload: failed or missing invoice transactions")
        if len({row["id"] for row in rows}) != len(rows):
            raise ValueError("Observed table contains duplicate IDs")
        records = []
        for index, (item, source) in enumerate(zip(transactions["items"], rows)):
            if item["status"] != "completed" or item["index"] != index or item["item"] != source:
                raise ValueError("Transaction identity/order differs from the observed table")
            expected_due = self._system("system_compare_dates", value=source["due_date"], reference=contract["reference_date"],
                                       input_formats=[DATE_FORMAT])["is_due"]
            choice = item["outputs"]["if_due"]
            if choice["case"] is not expected_due:
                raise ValueError("Incorrect due-date classification")
            if expected_due:
                record = choice["value"]
                if (record["id"] != source["id"] or record["position"] != source["position"]
                        or record["cells"][0] != source["id"] or record["cells"][1] != source["due_date"]):
                    raise ValueError("Invoice data is associated with the wrong table row")
                records.append(record["cells"])
        path = self.directory / "result.csv"
        self._system("system_write_csv", path=str(path), rows=records, columns=COLUMNS,
                     encoding="utf-8", delimiter=",", line_terminator="\r\n", overwrite=path.exists())
        validation = self._system("system_validate_csv", path=str(path), columns=COLUMNS,
                                  reference_path=contract["template_path"],
                                  date_columns={"DueDate": DATE_FORMAT, "InvoiceDate": DATE_FORMAT},
                                  decimal_columns={"TotalDue": 2}, id_column="ID",
                                  expected_ids=[row[0] for row in records], required_columns=COLUMNS,
                                  expected_rows=records)
        if validation.get("valid") is not True:
            raise ValueError(f"CSV validation failed: {validation}")
        if digest(path) != validation["sha256"]:
            raise ValueError("CSV changed after validation; upload blocked")
        result = {"path": str(path), "sha256": validation["sha256"], "row_count": len(records), "validated": True,
                  "validation": validation, "observed_rows": len(rows)}
        self.state["validated_csv"] = result
        self._save()
        return result

    def upload_and_verify(self, artifact):
        persisted = self.state.get("validated_csv")
        if (artifact.get("validated") is not True or persisted != artifact
                or digest(artifact["path"]) != artifact["sha256"]):
            raise ValueError("CSV is not the fully validated artifact; upload blocked")
        if not self.state.get("upload_dispatched"):
            self._tool("browser_check_state", guard_id=self.state["guard_id"])
            if self._table() != self.state["last_page_rows"]:
                raise ValueError("The final table page no longer matches the original run; upload blocked")
            # The website intentionally makes its native input transparent;
            # its containing upload control must be available on the last page.
            self._cli("wait", "#submit", "--state", "visible")
            self.state["upload_dispatched"] = True
            self._save()
            try:
                self._tool("browser_upload_verified", selector='#submit input[type="file"]',
                           path=artifact["path"], expected_sha256=artifact["sha256"],
                           guard_id=self.state["guard_id"])
            except Exception:
                # Upload may already have submitted. Observe; never upload again.
                pass
        def outcome():
            data = self._cli("get", "text", ".success-score")
            text = data.get("text", "")
            if "not the result" in text:
                return {"success": False, "message": text, "csv_path": artifact["path"]}
            if "You beat the challenge" in text:
                return {"success": True, "message": text, "csv_path": artifact["path"]}
            return None
        result = self._wait(outcome, "Challenge response after upload")
        self.state["challenge_result"] = result
        self._save()
        self._tool("browser_release_state", guard_id=self.state["guard_id"],
                   reason="Challenge submission result observed and persisted")
        if not result["success"]:
            raise RuntimeError(f"Challenge rejected the CSV: {result['message']}")
        return result
