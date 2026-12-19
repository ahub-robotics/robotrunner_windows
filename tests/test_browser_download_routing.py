"""Offline regression coverage for automatic link routing; no browser or GETs."""
from contextlib import contextmanager
import json
import shutil
import subprocess

import pytest

from toolset.browser import download_routing as routing


BOX = {"x": 10, "y": 20, "width": 120, "height": 30}
_NODE_HARNESS = r"""
const vm = require('node:vm');
let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', chunk => input += chunk);
process.stdin.on('end', () => {
  const {script, fixture} = JSON.parse(input);
  let document;
  const makeRoot = items => {
    const children = items.map(makeNode);
    return {children, querySelectorAll(selector) {
      if (selector === '[') throw new Error('invalid selector');
      const all = [];
      const walk = nodes => { for (const n of nodes) { all.push(n); walk(n.children); } };
      walk(children);
      return all.filter(n => selector === '*' ||
        (selector.startsWith('#') ? n.getAttribute('id') === selector.slice(1) :
         n.tagName.toLowerCase() === selector));
    }};
  };
  const makeNode = item => ({
    tagName: (item.tag || 'a').toUpperCase(),
    get ownerDocument() { return document; },
    get baseURI() { return item.base || fixture.base || fixture.url || 'https://example.test/start'; },
    getAttribute(name) { return Object.hasOwn(item.attrs || {}, name) ? item.attrs[name] : null; },
    hasAttribute(name) { return Object.hasOwn(item.attrs || {}, name); },
    getBoundingClientRect() { return item.box || {x:10,y:20,width:120,height:30}; },
    onclick: item.onclick ? function() {} : null,
    children: (item.children || []).map(makeNode),
    shadowRoot: item.shadow ? makeRoot(item.shadow) : null
  });
  const nodes = fixture.nodes || [];
  if (fixture.large) for (let i = 0; i < 100001; i++) nodes.push({tag:'span'});
  document = {...makeRoot(nodes), URL: fixture.url || 'https://example.test/start'};
  const window = {}; window.top = fixture.is_frame ? {} : window;
  const result = vm.runInNewContext(script, {document, window, URL});
  process.stdout.write(JSON.stringify(result));
});
"""


def envelope(data):
    return json.dumps({"ok": True, "exit_code": 0,
                       "stdout": json.dumps({"success": True, "data": data})})


def link(href="/invoices/example.csv", **attrs):
    return {"attrs": {"id": "download", "href": href, **attrs}}


class Executor:
    max_output = 24000

    def __init__(self, fixture=None, *, hrefs=None, box=None, eval_result=None, raw=None):
        self.fixture = fixture or {"nodes": [link()]}
        self.hrefs = list(hrefs) if hrefs is not None else [self.fixture["nodes"][0].get("attrs", {}).get("href")]
        self.box = box or BOX
        self.eval_result = eval_result
        self.raw = raw
        self.calls = []
        self.transactions = []

    @contextmanager
    def transaction(self, *, timeout_seconds):
        self.transactions.append(timeout_seconds)
        yield

    def run(self, argv):
        self.calls.append(argv)
        if self.raw is not None:
            return self.raw
        if argv[:2] == ["get", "attr"]:
            value = self.hrefs.pop(0) if len(self.hrefs) > 1 else self.hrefs[0]
            return envelope({"value": value})
        if argv[:2] == ["get", "box"]:
            return envelope(self.box)
        assert argv[0] == "eval", "Inspection must not click, navigate or fetch"
        if self.eval_result is not None:
            return envelope({"result": self.eval_result})
        node = shutil.which("node")
        if not node:
            pytest.skip("node is needed to execute the fixed inspection script offline")
        completed = subprocess.run([node, "-e", _NODE_HARNESS], input=json.dumps({
            "script": argv[1], "fixture": self.fixture}), capture_output=True, text=True, timeout=10, check=True)
        return envelope({"result": json.loads(completed.stdout)})


def test_css_link_resolves_its_base_uri_and_keeps_signed_query():
    executor = Executor({"url": "https://example.test/start", "base": "https://cdn.test/assets/",
                         "nodes": [link("report.CSV?token=a%2Fb&v=1#part", target="_blank")]})
    result = routing.inspect_download_link(executor, "#download", 10)
    assert result["url"] == "https://cdn.test/assets/report.CSV?token=a%2Fb&v=1#part"
    assert result["reference_resolution"] == "unique_css"
    assert [call[0] for call in executor.calls] == ["eval"]
    assert len(executor.transactions) == 1


def test_reference_matches_live_href_and_box_then_rereads_href():
    executor = Executor()
    result = routing.inspect_download_link(executor, "@e6121", 10)
    assert result["url"] == "https://example.test/invoices/example.csv"
    assert result["reference_resolution"] == "href_and_bounds"
    assert [call[:2] for call in executor.calls] == [
        ["get", "attr"], ["get", "box"], ["eval", executor.calls[2][1]], ["get", "attr"]]


@pytest.mark.parametrize("selector", ["#download", "@e7"])
def test_open_shadow_link_is_resolved_without_page_edit(selector):
    executor = Executor({"nodes": [{"tag": "component", "shadow": [link("./image.png")]}]},
                        hrefs=["./image.png"])
    result = routing.inspect_download_link(executor, selector, 10)
    assert result["url"] == "https://example.test/image.png"


@pytest.mark.parametrize("item", [
    {"tag": "button", "attrs": {"id": "download"}},
    link("blob:https://example.test/id"), link("javascript:void(0)"),
    link("data:text/csv,hello"), link("#download.csv"), link(""),
    link("/ordinary-page"), link("/file.html"),
    link(onclick="return createExport()"), {**link(), "onclick": True},
    link(download="renamed.csv"), link("https://user:password@example.test/file.pdf"),
])
def test_non_resource_controls_preserve_click_semantics(item):
    assert routing.inspect_download_link(Executor({"nodes": [item]}), "#download", 10) is None


@pytest.mark.parametrize("item", [
    link("/export?id=5", download=""),
    link(download="example.csv"),
    {**link("/invoice.pdf"), "tag": "area"},
    link("/invoice.jpeg"), link("/document.xlsx"),
])
def test_file_indicators_allow_automatic_resource_route(item):
    assert routing.inspect_download_link(Executor({"nodes": [item]}), "#download", 10)["url"]


def test_extensionless_custom_filename_keeps_native_download():
    assert routing.inspect_download_link(Executor({"nodes": [link("/export", download="export")]}),
                                         "#download", 10) is None


def test_no_href_reference_only_requires_successful_native_lookup():
    executor = Executor({"nodes": [{"tag": "button"}]}, hrefs=[None])
    assert routing.inspect_download_link(executor, "@e1", 10) is None
    assert len(executor.calls) == 1


@pytest.mark.parametrize("selector", ["#missing", "[", "a"])
def test_absent_invalid_or_nonunique_css_is_an_error(selector):
    executor = Executor({"nodes": [link(), link()]})
    with pytest.raises(ValueError, match="Selector|selector|coincidencias"):
        routing.inspect_download_link(executor, selector, 10)


def test_ref_href_change_aborts_without_returning_a_route():
    executor = Executor(hrefs=["/invoices/example.csv", "/different.csv"])
    with pytest.raises(ValueError, match="href changed"):
        routing.inspect_download_link(executor, "@e1", 10)
    assert len(executor.calls) == 4


@pytest.mark.parametrize("fixture", [
    {"nodes": [link(), link()]},
    {"nodes": [link(), {"tag": "iframe"}]},
    {"nodes": [link()], "is_frame": True},
])
def test_ambiguous_or_unverifiable_frame_reference_fails_closed(fixture):
    with pytest.raises(ValueError, match="Ambiguous"):
        routing.inspect_download_link(Executor(fixture), "@e1", 10)


@pytest.mark.parametrize("frame_context", [
    {"nodes": [link(), {"tag": "iframe"}]},
    {"nodes": [link()], "is_frame": True},
])
def test_css_cannot_certify_active_document_when_frames_exist(frame_context):
    executor = Executor({**frame_context, "base": "https://frame.test/assets/"})
    with pytest.raises(ValueError, match="AmbiguousDownloadFrame.*strategy=click.*browser_save_resource"):
        routing.inspect_download_link(executor, "#download", 10)


@pytest.mark.parametrize("field", ["has_child_frames", "is_frame_document"])
def test_python_rejects_framed_css_descriptor_even_if_script_returns_success(field):
    descriptor = {"ok": True, "inspection_complete": True, "matched_count": 1,
                  "scope": "current_document_and_open_shadow_roots", "tag_name": "a",
                  "href": "/main.csv", "url": "https://main.test/main.csv", "download": None,
                  "has_onclick": False, "base_uri": "https://main.test/",
                  "document_url": "https://main.test/", "has_child_frames": False,
                  "is_frame_document": False, "box": BOX, field: True}
    executor = Executor(eval_result=descriptor)
    with pytest.raises(ValueError, match="AmbiguousDownloadFrame.*strategy=click.*browser_save_resource"):
        routing.inspect_download_link(executor, "#download", 10)
    assert len(executor.calls) == 1


def test_css_shadow_root_frame_also_rejects_uncertified_document():
    executor = Executor({"nodes": [link(), {"tag": "component", "shadow": [{"tag": "iframe"}]}]})
    with pytest.raises(ValueError, match="AmbiguousDownloadFrame"):
        routing.inspect_download_link(executor, "#download", 10)


def test_reference_box_mismatch_does_not_guess_element():
    executor = Executor(box={**BOX, "x": 500})
    with pytest.raises(ValueError, match="DownloadSelectorNotFound"):
        routing.inspect_download_link(executor, "@e1", 10)


@pytest.mark.parametrize("box", [{}, {**BOX, "x": True}, {**BOX, "x": float("inf")}, {**BOX, "width": -1}])
def test_invalid_reference_bounds_are_rejected_before_eval(box):
    executor = Executor()
    executor.box = box
    with pytest.raises(ValueError, match="bounds"):
        routing.inspect_download_link(executor, "@e1", 10)
    assert len(executor.calls) == 2


@pytest.mark.parametrize("raw", [
    "not-json", "[]", "null", json.dumps({"ok": True, "stdout": "[]"}),
    json.dumps({"ok": True, "truncated": True, "stdout": "{}"}),
    json.dumps({"ok": True, "output_truncated": True, "stdout": "{}"}),
    json.dumps({"ok": True, "stdout": json.dumps({"success": True, "output_complete": False, "data": {}})}),
    envelope({"_rpa_output": {"complete": False}}),
    envelope({"result": {"ok": True}}),
    json.dumps({"ok": False, "stderr": "stale reference", "stdout": "{}"}),
])
def test_malformed_incomplete_or_failed_observation_is_error(raw):
    with pytest.raises(ValueError):
        routing.inspect_download_link(Executor(raw=raw), "#download", 10)


def test_dom_limit_rejects_partial_observation():
    executor = Executor({"nodes": [link()], "large": True})
    with pytest.raises(ValueError, match="InspectionLimitExceeded"):
        routing.inspect_download_link(executor, "#download", 10)


def test_output_budget_does_not_truncate_a_long_url():
    executor = Executor({"nodes": [link("/file.csv?token=" + "x" * 5000)]})
    executor.max_output = 4096
    with pytest.raises(ValueError, match="OutputBudgetExceeded"):
        routing.inspect_download_link(executor, "#download", 10)


def test_one_deadline_bounds_all_reference_reads(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(routing.time, "monotonic", lambda: clock[0])
    executor = Executor()
    original = executor.run

    def slow_run(argv):
        result = original(argv)
        clock[0] += .4
        return result

    executor.run = slow_run
    with pytest.raises(TimeoutError, match="budget exhausted"):
        routing.inspect_download_link(executor, "@e1", 1)
    assert len(executor.calls) == 3
    assert executor.transactions == [1]


@pytest.mark.parametrize("selector", ["", "  ", "@unknown", "x" * 8193])
def test_invalid_input_never_dispatches_browser_read(selector):
    executor = Executor()
    with pytest.raises(ValueError):
        routing.inspect_download_link(executor, selector, 10)
    assert executor.calls == []


@pytest.mark.parametrize("timeout", [0, -1, True, float("inf"), float("nan")])
def test_invalid_timeout_is_rejected(timeout):
    with pytest.raises(ValueError):
        routing.inspect_download_link(Executor(), "#download", timeout)
