"""Scraper: URLs desde una tabla con columnas de contexto, páginas vacías legítimas, fill_down y ritmo."""
from __future__ import annotations

import csv
import json

import pytest

from toolset.scraper import ScraperExecutor
from toolset.scraper.executor import wait_condition
from toolset.scraper.extract import extract_page
from toolset.scraper.fetch import FetchError, Fetcher, Page
from toolset.scraper.recipe import EmptyMarker, Recipe, RenderSpec

BASE = "https://rooms.test"


def rooms_page(rows: list[tuple[str | None, str]]) -> str:
    body = "".join(f"<tr class='opt'><td class='type'>{name or ''}</td><td class='price'>{price}</td></tr>"
                   for name, price in rows)
    return f"<html><body><table id='rooms'><tbody>{body}</tbody></table></body></html>"


EMPTY = "<html><body><p class='notice'>No disponible para tus fechas</p></body></html>"
BROKEN = "<html><body><p>Cargando…</p></body></html>"

RECIPE = {
    "recipe_id": "habitaciones", "domain": "rooms.test", "page_type": "list",
    "item_selector": "table#rooms tr.opt",
    "fields": [
        {"name": "tipo", "selector": "td.type", "fill_down": True},
        {"name": "precio", "selector": "td.price", "type": "number"},
    ],
    "empty_marker": {"text": "No disponible para tus fechas"},
}


class SequenceFetcher(Fetcher):
    """Devuelve el contenido por URL; una lista se consume en orden (reintentos)."""

    def __init__(self, pages):
        super().__init__(delay_seconds=0, respect_robots=False)
        self.pages, self.calls = pages, []

    def get(self, url, *, mode="http", use_cache=True, **options):
        self.calls.append((url, options))
        content = self.pages.get(url)
        if content is None:
            raise FetchError(url, "HTTP 404", 404)
        if isinstance(content, list):
            content = content.pop(0) if len(content) > 1 else content[0]
        return Page(url, url, 200, content, 0.0, mode)


def call(executor, name, **kwargs):
    return json.loads(executor.run_tool(name, **kwargs))


def make(tmp_path, pages, **settings):
    return ScraperExecutor(base_dir=tmp_path, fetcher=SequenceFetcher(pages), settings={"page_retries": 1, **settings})


def week_url(hotel, week):
    return f"{BASE}/hotel/{hotel}.html?checkin=2027-01-{week:02d}"


def test_fill_down_inherits_grouped_rows_without_missing_errors():
    recipe = Recipe.model_validate(RECIPE)
    result = extract_page(rooms_page([("Doble", "100"), (None, "120"), ("Suite", "200"), (None, "1.250,50")]),
                          f"{BASE}/x", recipe)
    assert [row["tipo"] for row in result["items"]] == ["Doble", "Doble", "Suite", "Suite"]
    assert result["errors"] == [] and result["empty"] is False


def test_empty_marker_marks_legit_empty_pages():
    recipe = Recipe.model_validate(RECIPE)
    assert extract_page(EMPTY, f"{BASE}/x", recipe)["empty"] is True
    assert extract_page(BROKEN, f"{BASE}/x", recipe)["empty"] is False
    by_url = Recipe.model_validate({**RECIPE, "empty_marker": {"url_pattern": r"/searchresults.*without_av"}})
    assert extract_page(BROKEN, f"{BASE}/searchresults?hlrd=without_av", by_url)["empty"] is True
    with pytest.raises(ValueError):
        EmptyMarker()


def test_run_from_csv_carries_context_and_reports_page_status(tmp_path):
    source = tmp_path / "semanas.csv"
    with source.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["hotel", "semana", "url"])
        writer.writerow(["A", 1, week_url("a", 1)])
        writer.writerow(["A", 2, week_url("a", 2)])
        writer.writerow(["B", 1, week_url("b", 1)])
        writer.writerow(["B", 2, week_url("b", 2)])
    pages = {
        week_url("a", 1): rooms_page([("Doble", "100"), (None, "110")]),
        week_url("a", 2): EMPTY,
        week_url("b", 1): rooms_page([("Suite", "300")]),
        week_url("b", 2): BROKEN,  # sin elementos ni señal tras el reintento -> error
    }
    executor = make(tmp_path, pages)
    assert call(executor, "scraper_save_recipe", recipe=RECIPE, sample_urls=[week_url("a", 1)],
                validation_urls=[week_url("a", 2), week_url("b", 1)])["ok"]
    # En la ejecución, b1 llega primero a medio cargar y se recupera al reintentar.
    executor.fetcher.pages[week_url("b", 1)] = [BROKEN, rooms_page([("Suite", "300")])]
    run = call(executor, "scraper_run", recipe_id="habitaciones", page_rows=True,
               urls_from={"path": str(source), "field": "url", "carry": ["hotel", "semana"]})["data"]
    assert run["pages_ok"] == 3 and run["pages_failed"] == 1 and run["pages_empty"] == 1
    rows = executor.datasets.get(run["dataset_id"]).public_rows()
    assert [(r["hotel"], r["semana"], r["tipo"], r["precio"], r["page_status"]) for r in rows] == [
        ("A", 1, "Doble", 100, "ok"), ("A", 1, "Doble", 110, "ok"),
        ("A", 2, None, None, "empty"),
        ("B", 1, "Suite", 300, "ok"),
        ("B", 2, None, None, "error"),
    ]
    # La columna de la URL consultada viaja siempre con cada fila.
    columns = ["url", "hotel", "semana", "tipo", "precio", "page_status"]
    assert executor.datasets.get(run["dataset_id"]).columns == columns
    exported = call(executor, "scraper_export", dataset_id=run["dataset_id"], path=str(tmp_path / "out.csv"))
    assert exported["data"]["columns"] == columns
    chosen = call(executor, "scraper_export", dataset_id=run["dataset_id"], path=str(tmp_path / "pick.csv"),
                  columns=["tipo", "precio"])
    assert chosen["data"]["columns"] == ["tipo", "precio"]
    # Las vacías legítimas no cuentan como drift ni como filas sospechosas.
    review = call(executor, "scraper_review", dataset_id=run["dataset_id"], objective="precios", use_llm=False)
    assert review["data"]["checks"]["rows"] == 3 and review["data"]["checks"]["duplicates"] == 0
    assert review["data"]["checks"]["pages"]["empty_by_marker"] == 1


def test_urls_from_requires_one_source_and_known_columns(tmp_path):
    source = tmp_path / "t.json"
    source.write_text(json.dumps([{"url": week_url("a", 1), "hotel": "A"}]), encoding="utf-8")
    executor = make(tmp_path, {week_url("a", 1): rooms_page([("Doble", "100")]), week_url("a", 2): EMPTY,
                               week_url("b", 1): rooms_page([("Suite", "90")])})
    only_empty = call(executor, "scraper_save_recipe", recipe=RECIPE, sample_urls=[week_url("a", 1)],
                      validation_urls=[week_url("a", 2)])
    assert not only_empty["ok"]  # validar solo con páginas vacías no demuestra nada
    assert call(executor, "scraper_save_recipe", recipe=RECIPE, sample_urls=[week_url("a", 1)],
                validation_urls=[week_url("a", 2), week_url("b", 1)])["ok"]
    bad = call(executor, "scraper_run", recipe_id="habitaciones",
               urls_from={"path": str(source), "field": "url", "carry": ["semana"]})
    assert not bad["ok"] and "carry" in bad["error"]["message"]
    with pytest.raises(ValueError, match="dataset_id o path"):
        call(executor, "scraper_run", recipe_id="habitaciones",
             urls_from={"path": str(source), "dataset_id": "ds_x", "field": "url"})
    every = call(executor, "scraper_run", recipe_id="habitaciones",
                 urls_from={"path": str(source), "field": "url", "carry": ["*"]})["data"]
    assert every["sample"][0] == {"url": week_url("a", 1), "hotel": "A", "tipo": "Doble", "precio": 100}


def test_site_pace_takes_the_most_prudent_values(tmp_path):
    executor = make(tmp_path, {}, concurrency=4, delay_seconds=0.3,
                    domains={"rooms.test": {"delay_seconds": 2, "concurrency": 2}})
    assert executor._pace(f"{BASE}/x", RenderSpec(mode="browser", concurrency=1)) == (2, 1)
    assert executor._pace(f"{BASE}/x", RenderSpec(delay_seconds=5)) == (5, 2)
    assert executor._pace("https://other.test/x", None) == (0.3, 4)


def test_wait_condition_waits_for_content_or_empty_signal():
    marker = EmptyMarker(text="No disponible", selector="//p[@class='x']", selector_type="xpath",
                         url_pattern="without_av")
    condition = wait_condition(RenderSpec(mode="browser", wait_selector="table#rooms"), marker)
    assert "document.querySelector(\"table#rooms\")" in condition
    assert "document.evaluate" in condition and "no disponible" in condition and "RegExp" in condition
    assert wait_condition(RenderSpec(mode="http", wait_selector="x"), marker) is None
    assert wait_condition(RenderSpec(mode="browser", wait_selector="x"), None) is None


def test_browser_mode_opens_the_robot_chrome_when_autolaunch_is_on(monkeypatch):
    import toolset.browser.chrome_launcher as launcher
    import toolset.scraper.fetch as fetch
    opened = []
    monkeypatch.setenv("RPA_CHROME_AUTOLAUNCH", "1")
    monkeypatch.setattr(launcher, "ensure_chrome_cdp", lambda target: opened.append(target))
    monkeypatch.setattr(fetch.CdpRenderer, "render", lambda self, url, **options: Page(url, url, 200, "<html/>", 0, "browser"))
    page = Fetcher(cdp=9223, respect_robots=False, delay_seconds=0)._render(f"{BASE}/x")
    assert opened == ["9223"] and page.mode == "browser"
    monkeypatch.setenv("RPA_CHROME_AUTOLAUNCH", "0")
    Fetcher(cdp=9223, respect_robots=False, delay_seconds=0)._render(f"{BASE}/x")
    assert opened == ["9223"]


def test_sample_comes_from_the_url_file_not_from_invented_urls(tmp_path):
    source = tmp_path / "consultas.csv"
    urls = [week_url(h, w) for h in "abc" for w in (1, 2)]
    with source.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["url"])
        writer.writerows([[u] for u in urls])
    executor = make(tmp_path, {u: rooms_page([("Doble", "100")]) for u in urls})
    result = call(executor, "scraper_fetch_sample", urls_from={"path": str(source), "field": "url"}, count=3)
    assert [page["url"] for page in result["data"]["pages"]] == [urls[0], urls[2], urls[5]]
    with pytest.raises(ValueError, match="urls_from"):
        call(executor, "scraper_fetch_sample")


def test_carry_column_is_not_erased_by_an_empty_field_with_the_same_name():
    from toolset.scraper.executor import _with_context
    assert _with_context({"checkin": "2027-01-04"}, {"checkin": None, "precio": 10}) == {
        "checkin": "2027-01-04", "precio": 10}
    assert _with_context({"checkin": "a"}, {"checkin": "b"}) == {"checkin": "b"}


def test_hung_robot_chrome_is_restarted(monkeypatch):
    from toolset.browser import chrome_launcher as cl
    states = iter(["busy"] * 3 + ["free", "free"])
    monkeypatch.setattr(cl, "_own_hung_chrome", lambda port: [999999])
    monkeypatch.setattr(cl, "_profile_processes", lambda: [])
    monkeypatch.setattr(cl, "_cdp_status", lambda port: next(states, "free"))
    monkeypatch.setenv("RPA_CHROME_HUNG_GRACE", "0")
    monkeypatch.setattr(cl.os, "kill", lambda pid, sig: None)
    assert cl._restart_hung_chrome(9223) is True


def test_foreign_chrome_on_port_is_not_touched(monkeypatch):
    from toolset.browser import chrome_launcher as cl
    monkeypatch.setattr(cl, "_own_hung_chrome", lambda port: [])
    assert cl._restart_hung_chrome(9223) is False


def test_rendered_pages_are_reused_from_disk(tmp_path, monkeypatch):
    from toolset.scraper.fetch import Fetcher, Page
    calls = []

    def render(self, url, **_):
        calls.append(url)
        return Page(url, url, 200, "<html>" + "x" * 40000 + "</html>", 0.1, "browser")
    monkeypatch.setattr(Fetcher, "_render", render)
    monkeypatch.setattr(Fetcher, "allowed", lambda self, url: True)
    first = Fetcher(page_cache_dir=tmp_path, delay_seconds=0)
    first.get("https://example.com/a", mode="browser")
    again = Fetcher(page_cache_dir=tmp_path, delay_seconds=0).get("https://example.com/a", mode="browser")
    assert calls == ["https://example.com/a"] and again.from_cache
    Fetcher(page_cache_dir=tmp_path, delay_seconds=0).get("https://example.com/a", mode="browser", use_cache=False)
    assert len(calls) == 2


def test_amount_field_as_long_text_fails_recipe_test(tmp_path):
    from toolset.scraper.recipe import Recipe
    executor = make(tmp_path, {week_url("a", 1): rooms_page([("Doble", "€ 917 € 850 Precio actual € 850")])})
    recipe = json.loads(json.dumps(RECIPE))
    for field in recipe["fields"]:
        if field["name"] == "precio":
            field["type"] = "string"
            field.pop("regex", None)
    result = executor._test(Recipe.model_validate(recipe), [week_url("a", 1)], [])
    assert any("importe" in problem for problem in result["problems"])


def test_noisy_amount_fields_detected():
    from types import SimpleNamespace as N
    from toolset.scraper.executor import noisy_amount_fields
    recipe = N(fields=[N(name="total_price"), N(name="tipo")])
    rows = [{"total_price": "€ 917 € 850 Precio actual € 850", "tipo": "Doble"},
            {"total_price": "€ 1.141 € 1.058 Total", "tipo": "Suite"}]
    assert noisy_amount_fields(rows, recipe) == ["total_price"]
    assert noisy_amount_fields([{"total_price": 850.31}], recipe) == []


def test_run_counts_cached_pages_without_deadlock(tmp_path):
    import threading
    source = tmp_path / "s.csv"
    source.write_text(f"url\n{week_url('a', 1)}\n", encoding="utf-8")
    executor = make(tmp_path, {week_url("a", 1): rooms_page([("Doble", "100")]), week_url("a", 2): EMPTY,
                               week_url("b", 1): rooms_page([("Suite", "300")])})
    assert call(executor, "scraper_save_recipe", recipe=RECIPE, sample_urls=[week_url("a", 1)],
                validation_urls=[week_url("a", 2), week_url("b", 1)])["ok"]
    real_get = executor._get

    def cached_get(*args, **kwargs):
        page = real_get(*args, **kwargs)
        page.from_cache = True
        return page
    executor._get = cached_get
    box = {}
    worker = threading.Thread(target=lambda: box.update(run=call(
        executor, "scraper_run", recipe_id="habitaciones", urls_from={"path": str(source), "field": "url"})))
    worker.start()
    worker.join(timeout=20)
    assert not worker.is_alive(), "scraper_run se bloqueó contando páginas de caché"
    assert box["run"]["data"]["pages_from_cache"] == 1


def test_run_with_empty_url_table_returns_empty_exportable_dataset(tmp_path):
    source = tmp_path / "reintentos.csv"
    source.write_text("hotel,semana,url\n", encoding="utf-8")
    executor = make(tmp_path, {week_url("a", 1): rooms_page([("Doble", "100")]), week_url("a", 2): EMPTY,
                               week_url("b", 1): rooms_page([("Suite", "300")])})
    assert call(executor, "scraper_save_recipe", recipe=RECIPE, sample_urls=[week_url("a", 1)],
                validation_urls=[week_url("a", 2), week_url("b", 1)])["ok"]
    run = call(executor, "scraper_run", recipe_id="habitaciones", page_rows=True,
               urls_from={"path": str(source), "field": "url", "carry": ["hotel", "semana"]})
    assert run["ok"] and run["data"]["rows"] == 0
    out = call(executor, "scraper_export", dataset_id=run["data"]["dataset_id"], path=str(tmp_path / "r.csv"))
    assert out["ok"]
    assert (tmp_path / "r.csv").read_text(encoding="utf-8-sig").splitlines()[0] == "url,hotel,semana,tipo,precio,page_status"


def test_cached_error_page_is_refetched_once(tmp_path):
    from toolset.scraper.fetch import Fetcher, Page
    fetcher = Fetcher(page_cache_dir=tmp_path, page_cache_ttl=3600)
    page = Page(url="https://example.com/a", final_url="https://example.com/a", status=200,
                html="x" * 40000, elapsed=0.1, mode="http")
    fetcher._store_page(page)
    assert fetcher._disk_page("https://example.com/a") is not None
    fetcher.forget("https://example.com/a")
    assert fetcher._disk_page("https://example.com/a") is None


def test_run_args_fresh_defaults_false():
    from toolset.scraper.executor import RunArgs
    assert "fresh" in RunArgs.model_fields and RunArgs.model_fields["fresh"].default is False
