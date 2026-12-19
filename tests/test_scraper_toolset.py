"""Pruebas offline del scraping por recetas: sin red ni LLM."""
from __future__ import annotations

import json

import pytest

from toolset.scraper import Recipe, ScraperExecutor
from toolset.scraper.extract import extract_page, parse_number, probe, sketch_html
from toolset.scraper.fetch import FetchError, Fetcher, Page
from toolset.scraper.review import ReviewVerdict, profile_dataset

BASE = "https://shop.test"
RATINGS = ["One", "Two", "Three", "Four", "Five"]


def listing(page: int, pages: int = 3, per_page: int = 4, broken: bool = False) -> str:
    items = []
    for index in range(per_page):
        number = (page - 1) * per_page + index
        title_class = "name-changed" if broken else "title"
        items.append(f"""
        <article class="product_pod">
          <h3><a class="{title_class}" href="/item/{number}.html" title="Libro {number}">Libro {number}…</a></h3>
          <p class="star-rating {RATINGS[number % 5]}"></p>
          <p class="price_color">£{10 + number}.{number % 10}9</p>
          <p class="instock availability">In stock</p>
        </article>""")
    nav = f'<li class="next"><a href="page-{page + 1}.html">next</a></li>' if page < pages else ""
    return f"""<html><head><title>Página {page}</title><script>var x = 1;</script></head>
    <body><div class="page_inner"><ol class="row">{''.join(items)}</ol><ul class="pager">{nav}</ul></div></body></html>"""


def detail(number: int) -> str:
    return f"""<html><body><div class="product_main"><h1>Libro {number}</h1>
    <p class="price_color">£{10 + number}.50</p></div>
    <table class="table"><tr><th>UPC</th><td>upc{number:04d}</td></tr>
    <tr><th>Availability</th><td>In stock ({number + 2} available)</td></tr></table></body></html>"""


class FakeFetcher(Fetcher):
    def __init__(self, pages: dict[str, str]):
        super().__init__(delay_seconds=0, respect_robots=False)
        self.pages, self.calls = pages, []

    def get(self, url, *, mode="http", use_cache=True, **_options):
        self.calls.append(url)
        if url not in self.pages:
            raise FetchError(url, "HTTP 404", 404)
        return Page(url, url, 200, self.pages[url], 0.0, mode)


def site(pages=3, broken_from=None):
    content = {f"{BASE}/catalogue/page-{page}.html": listing(page, pages, broken=bool(broken_from and page >= broken_from))
               for page in range(1, pages + 1)}
    content.update({f"{BASE}/item/{number}.html": detail(number) for number in range(pages * 4)})
    return content


LIST_RECIPE = {
    "recipe_id": "catalogo", "domain": "shop.test", "page_type": "list",
    "item_selector": "article.product_pod",
    "fields": [
        {"name": "titulo", "selector": "h3 a.title", "attribute": "title"},
        {"name": "url", "selector": "h3 a.title::attr(href)", "type": "url"},
        {"name": "precio", "selector": ".price_color", "type": "number"},
        {"name": "estrellas", "selector": "p.star-rating", "attribute": "class",
         "value_map": {"One": 1, "Two": 2, "Three": 3, "Four": 4, "Five": 5}, "type": "integer"},
    ],
    "pagination": {"next_selector": "li.next a", "max_pages": 50},
    "key_fields": ["url"],
}
DETAIL_RECIPE = {
    "recipe_id": "ficha", "domain": "shop.test", "page_type": "detail",
    "fields": [
        {"name": "titulo", "selector": "div.product_main h1"},
        {"name": "upc", "selector": "//th[normalize-space()='UPC']/following-sibling::td", "selector_type": "xpath"},
        {"name": "stock", "selector": "//th[normalize-space()='Availability']/following-sibling::td",
         "selector_type": "xpath", "regex": r"(\d+) available", "type": "integer"},
    ],
}


@pytest.fixture
def executor(tmp_path):
    def make(pages=None, reviewer=None):
        return ScraperExecutor(base_dir=tmp_path, fetcher=FakeFetcher(pages or site()), reviewer_factory=reviewer)
    return make


def call(executor, name, **kwargs):
    return json.loads(executor.run_tool(name, **kwargs))


@pytest.mark.parametrize("text, expected", [
    ("£51.77", 51.77), ("1.234,56 €", 1234.56), ("1,234.56", 1234.56), ("12 500 €", 12500),
    ("0.125", 0.125), ("Precio: -3", -3), ("2,5", 2.5), ("sin número", None),
])
def test_parse_number(text, expected):
    assert parse_number(text) == expected


def test_extract_page_handles_pseudo_selectors_value_map_and_next_link():
    recipe = Recipe.model_validate(LIST_RECIPE)
    url = f"{BASE}/catalogue/page-1.html"
    result = extract_page(listing(1), url, recipe)
    assert len(result["items"]) == 4 and not result["errors"]
    assert result["items"][0] == {"titulo": "Libro 0", "url": f"{BASE}/item/0.html", "precio": 10.09, "estrellas": 1}
    assert result["next_url"] == f"{BASE}/catalogue/page-2.html"


def test_detail_xpath_and_regex():
    result = extract_page(detail(7), f"{BASE}/item/7.html", Recipe.model_validate(DETAIL_RECIPE))
    assert result["items"] == [{"titulo": "Libro 7", "upc": "upc0007", "stock": 9}]


def test_sketch_collapses_repetitions_and_drops_scripts():
    sketch = sketch_html(listing(1), f"{BASE}/catalogue/page-1.html")
    assert "var x" not in sketch
    assert "+2 hermanos más como <article.product_pod>" in sketch
    assert 'href="https://shop.test/item/0.html"' in sketch
    assert probe(listing(1), BASE, "p.price_color")["matches"] == 4


def test_recipe_validation_rules():
    with pytest.raises(ValueError):
        Recipe.model_validate({**LIST_RECIPE, "item_selector": None})
    with pytest.raises(ValueError):
        Recipe.model_validate({**LIST_RECIPE, "key_fields": ["inexistente"]})
    with pytest.raises(ValueError):
        Recipe.model_validate({**LIST_RECIPE, "pagination": {"next_selector": "a", "url_template": "x{page}"}})


def test_save_requires_unseen_pages_and_rejects_failing_recipes(executor):
    tool = executor()
    sample = [f"{BASE}/catalogue/page-1.html"]
    assert call(tool, "scraper_save_recipe", recipe=LIST_RECIPE, sample_urls=sample)["error"]["type"] == "ValidationRequired"
    wrong = {**LIST_RECIPE, "key_fields": [], "fields": [{**LIST_RECIPE["fields"][0], "selector": "h3 a.missing"}]}
    rejected = call(tool, "scraper_save_recipe", recipe=wrong, sample_urls=sample,
                    validation_urls=[f"{BASE}/catalogue/page-2.html"])
    assert rejected["error"]["type"] == "RecipeNotValidated"
    expected = [{"url": sample[0], "item_index": 1, "values": {"titulo": "Libro 1", "precio": 11.19}}]
    tested = call(tool, "scraper_test_recipe", recipe=LIST_RECIPE, urls=sample, expected=expected)["data"]
    assert tested["passed"] and tested["fill_rate"]["precio"] == 1.0
    bad = call(tool, "scraper_test_recipe", recipe=LIST_RECIPE, urls=sample,
               expected=[{"url": sample[0], "values": {"precio": 99}}])["data"]
    assert not bad["passed"] and bad["mismatches"][0]["field"] == "precio"
    saved = call(tool, "scraper_save_recipe", recipe=LIST_RECIPE, sample_urls=sample,
                 validation_urls=[f"{BASE}/catalogue/page-3.html"], expected=expected)["data"]
    assert saved["version"] == 1
    assert call(tool, "scraper_find_recipes", url=f"{BASE}/x")["data"]["recipes"][0]["recipe_id"] == "catalogo"
    again = call(tool, "scraper_save_recipe", recipe=LIST_RECIPE, sample_urls=sample,
                 validation_urls=[f"{BASE}/catalogue/page-2.html"])["data"]
    assert again["version"] == 2


def test_bulk_run_follows_pagination_then_details_without_llm(executor, tmp_path):
    tool = executor()
    call(tool, "scraper_save_recipe", recipe=LIST_RECIPE, sample_urls=[f"{BASE}/catalogue/page-1.html"],
         validation_urls=[f"{BASE}/catalogue/page-2.html"])
    call(tool, "scraper_save_recipe", recipe=DETAIL_RECIPE, sample_urls=[f"{BASE}/item/0.html"],
         validation_urls=[f"{BASE}/item/5.html"])
    run = call(tool, "scraper_run", recipe_id="catalogo", start_urls=[f"{BASE}/catalogue/page-1.html"])["data"]
    assert run["status"] == "completed" and run["rows"] == 12 and run["pages_ok"] == 3
    details = call(tool, "scraper_run", recipe_id="ficha",
                   urls_from={"dataset_id": run["dataset_id"], "field": "url"})["data"]
    assert details["rows"] == 12 and details["pages_failed"] == 0
    rows = call(tool, "scraper_dataset_rows", dataset_id=details["dataset_id"], limit=100)["data"]["rows"]
    assert [row["upc"] for row in rows] == [f"upc{number:04d}" for number in range(12)]
    limited = call(tool, "scraper_run", recipe_id="catalogo", start_urls=[f"{BASE}/catalogue/page-1.html"],
                   max_pages=2)["data"]
    assert limited["rows"] == 8 and "límite" in limited["stop_reason"]
    exported = call(tool, "scraper_export", dataset_id=run["dataset_id"], path="out/libros.xlsx",
                    columns=["titulo", "precio"], rename={"titulo": "Título"})["data"]
    from openpyxl import load_workbook
    sheet = load_workbook(exported["path"]).active
    assert [cell.value for cell in sheet[1]] == ["Título", "precio"] and sheet.max_row == 13
    assert call(tool, "scraper_export", dataset_id=run["dataset_id"], path="out/libros.xlsx")["error"]["type"] == "FileExists"
    formatted = call(tool, "scraper_export", dataset_id=run["dataset_id"], path="out/moneda.xlsx",
                     columns=["titulo", "precio"], rename={"precio": "Price"},
                     number_formats={"Price": "\u00a3#,##0.00"})["data"]
    assert formatted["applied_formats"]["Price"]["format"] == "\u00a3#,##0.00"
    price = load_workbook(formatted["path"]).active["B2"]
    if isinstance(price.value, (int, float)):
        assert price.number_format == "\u00a3#,##0.00"
    assert call(tool, "scraper_export", dataset_id=run["dataset_id"], path="out/x.csv",
                number_formats={"precio": "0.00"})["error"]["type"] == "UnsupportedFormat"


def test_drift_detection_stops_bulk_run(executor):
    pages = site(pages=8, broken_from=2)
    tool = executor(pages)
    call(tool, "scraper_save_recipe", recipe=LIST_RECIPE, sample_urls=[f"{BASE}/catalogue/page-1.html"],
         single_page_site=True)
    run = call(tool, "scraper_run", recipe_id="catalogo", start_urls=[f"{BASE}/catalogue/page-1.html"])["data"]
    assert run["status"] == "drift_detected" and run["pages_ok"] < 8


def test_review_flags_problems_and_calls_reviewer_with_summary_only(executor):
    seen = {}

    class FakeReviewer:
        def with_structured_output(self, schema):
            assert schema is ReviewVerdict
            return self

        def invoke(self, messages, config=None):
            seen["payload"] = json.loads(messages[1]["content"])
            return ReviewVerdict(verdict="fix_needed", issues=[{
                "field": "precio", "severity": "high", "description": "atípico",
                "affected_rows": [3], "suggested_fix": "revisar"}])

    pages = site(pages=3)
    pages[f"{BASE}/catalogue/page-2.html"] = pages[f"{BASE}/catalogue/page-2.html"].replace("£15.59", "£99999.59")
    tool = executor(pages, reviewer=lambda config: FakeReviewer())
    call(tool, "scraper_save_recipe", recipe=LIST_RECIPE, sample_urls=[f"{BASE}/catalogue/page-1.html"],
         validation_urls=[f"{BASE}/catalogue/page-3.html"])
    run = call(tool, "scraper_run", recipe_id="catalogo", start_urls=[f"{BASE}/catalogue/page-1.html"])["data"]
    review = call(tool, "scraper_review", dataset_id=run["dataset_id"], objective="libros con precio")["data"]
    assert review["llm_review"]["verdict"] == "fix_needed"
    reasons = {row["_row"]: row["reasons"] for row in review["checks"]["suspicious"]}
    assert any("atípico" in reason for reason in reasons[5])
    assert seen["payload"]["resumen"]["rows"] == 12 and "suspicious" in seen["payload"]["resumen"]


def test_profile_detects_duplicates_and_constant_columns():
    recipe = Recipe.model_validate({**LIST_RECIPE, "key_fields": ["url"]})
    rows = [{"titulo": "Menú", "url": f"{BASE}/a", "precio": 1.0, "estrellas": 1, "_url": "p"} for _ in range(12)]
    profile = profile_dataset(rows, recipe)
    assert profile["duplicates"] == 11
    assert "warning" in profile["columns"]["titulo"]


def test_reextract_replaces_only_affected_pages_and_edit_rows(executor):
    pages = site(pages=3)
    tool = executor(pages)
    call(tool, "scraper_save_recipe", recipe=LIST_RECIPE, sample_urls=[f"{BASE}/catalogue/page-1.html"],
         validation_urls=[f"{BASE}/catalogue/page-2.html"])
    run = call(tool, "scraper_run", recipe_id="catalogo", start_urls=[f"{BASE}/catalogue/page-1.html"])["data"]
    page2 = f"{BASE}/catalogue/page-2.html"
    pages[page2] = listing(2, per_page=2)
    result = call(tool, "scraper_reextract", dataset_id=run["dataset_id"], urls=[page2])["data"]
    assert result["rows_before"] == 12 and result["rows_after"] == 10
    rows = call(tool, "scraper_dataset_rows", dataset_id=run["dataset_id"], limit=100)["data"]["rows"]
    assert [row["titulo"] for row in rows[3:7]] == ["Libro 3", "Libro 2", "Libro 3", "Libro 8"]
    edited = call(tool, "scraper_edit_rows", dataset_id=run["dataset_id"], drop_rows=[0, 1], reason="prueba")["data"]
    assert edited["rows_after"] == 8


def test_agent_module_resolves_dataset_references_and_builds_offline(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-not-a-real-key")
    from agents import ScraperAgent as module
    tool = ScraperExecutor(base_dir=tmp_path, fetcher=FakeFetcher(site()))
    call(tool, "scraper_save_recipe", recipe=LIST_RECIPE, sample_urls=[f"{BASE}/catalogue/page-1.html"],
         validation_urls=[f"{BASE}/catalogue/page-2.html"])
    run = call(tool, "scraper_run", recipe_id="catalogo", start_urls=[f"{BASE}/catalogue/page-1.html"])["data"]
    reference = {"__rpa_dataset__": {"dataset_id": run["dataset_id"], "fields": ["titulo", "precio"]}}
    rows = module.resolve_dataset_refs(reference, tool)
    assert len(rows) == 12 and rows[0] == {"titulo": "Libro 0", "precio": 10.09}
    wrapped = module.resolve_dataset_refs({"filas": reference, "total": 12}, tool)
    assert wrapped["total"] == 12 and len(wrapped["filas"]) == 12

    from langchain_core.messages import AIMessage
    text = json.dumps(reference)
    resolved = json.loads(module._final_value({"messages": [AIMessage(content=text)]}, tool))
    assert resolved[1]["titulo"] == "Libro 1"
    assert module.build_scraper_agent(executor=tool) is not None
    assert "scraper_run" in {item.name for item in module.tools}


def test_robots_rules_support_wildcards_anchor_and_longest_match():
    from toolset.scraper.robots import RobotsRules
    rules = RobotsRules("""
User-agent: *
Disallow: /*?MinPrice=*
Disallow: /*&MinPrice=*
Disallow: /*pg=7*
Disallow: /*?pg=1$
Disallow: /Detail/
Allow: /seguros/$
Disallow: /seguros/*

User-agent: OtherBot
Disallow: /
""")
    agent = "Mozilla/5.0 RPA-Agent-Scraper/1.0"
    assert rules.can_fetch(agent, "https://x.es/audi/q5/segunda-mano/")
    assert rules.can_fetch(agent, "https://x.es/audi/q5/segunda-mano/?pg=2")
    assert not rules.can_fetch(agent, "https://x.es/audi/q5/segunda-mano/?pg=7")
    assert not rules.can_fetch(agent, "https://x.es/audi/q5/segunda-mano/?pg=1")
    assert rules.can_fetch(agent, "https://x.es/audi/q5/segunda-mano/?pg=1&or=-1")
    assert not rules.can_fetch(agent, "https://x.es/coches/?MinPrice=25000")
    assert not rules.can_fetch(agent, "https://x.es/coches/?a=1&MinPrice=25000")
    assert not rules.can_fetch(agent, "https://x.es/Detail/1")
    assert rules.can_fetch(agent, "https://x.es/seguros/")
    assert not rules.can_fetch(agent, "https://x.es/seguros/coche")
    assert not rules.can_fetch("OtherBot/2.0", "https://x.es/audi/")


EMBEDDED = """<html><body><div class="card"><h2>Coche 0</h2></div>
<script type="application/ld+json">{"@type": "WebPage", "name": "Listado"}</script>
<script>window.__STATE__ = JSON.parse("{\\"results\\":{\\"items\\":[{\\"id\\":\\"a1\\",\\"title\\":\\"Coche 0\\",\\"price\\":{\\"amount\\":12500},\\"km\\":\\"120.000 km\\",\\"tags\\":[\\"Diesel\\",\\"ECO\\"]},{\\"id\\":\\"a2\\",\\"title\\":\\"Coche 1\\",\\"price\\":{\\"amount\\":9900.5},\\"km\\":\\"80.500 km\\",\\"tags\\":[\\"Gasolina\\"]},{\\"id\\":\\"a3\\",\\"title\\":\\"Coche 2\\",\\"price\\":{\\"amount\\":15000},\\"km\\":\\"5.000 km\\",\\"tags\\":[]}]}}");
var other = {"config": {"flags": [{"name": "x", "on": true}, {"name": "y", "on": false}]}, "pad": "%s"};</script>
</body></html>""" % ("p" * 300)


def test_embedded_json_discovery_paths_and_json_recipes(executor):
    from toolset.scraper.embedded import embedded_json, json_outline, json_path
    from toolset.scraper.extract import parse_html
    blobs = embedded_json(parse_html(EMBEDDED, BASE))
    assert {"ld+json", "__STATE__", "other"} <= set(blobs)
    assert json_path(blobs["__STATE__"], "results.items[*].price.amount") == [12500, 9900.5, 15000]
    assert json_path(blobs["other"], "config.flags[-1].name") == ["y"]
    assert "results.items[*]  (3 elementos)" in json_outline(blobs["__STATE__"])
    recipe = Recipe.model_validate({
        "recipe_id": "estado", "domain": "shop.test", "page_type": "list", "json_blob": "__STATE__",
        "item_selector": "results.items[*]", "item_selector_type": "json",
        "fields": [{"name": "titulo", "selector": "title", "selector_type": "json"},
                   {"name": "precio", "selector": "price.amount", "selector_type": "json", "type": "number"},
                   {"name": "km", "selector": "km", "selector_type": "json", "type": "integer"},
                   {"name": "etiquetas", "selector": "tags", "selector_type": "json", "many": True, "join": ", ",
                    "required": False}]})
    result = extract_page(EMBEDDED, f"{BASE}/x", recipe)
    assert result["items"][1] == {"titulo": "Coche 1", "precio": 9900.5, "km": 80500, "etiquetas": "Gasolina"}
    assert result["items"][0]["etiquetas"] == "Diesel, ECO"
    with pytest.raises(ValueError):
        Recipe.model_validate({**recipe.model_dump(), "json_blob": None})
    tool = executor({f"{BASE}/x": EMBEDDED})
    sample = call(tool, "scraper_fetch_sample", urls=[f"{BASE}/x"])["data"]["pages"][0]
    assert "results.items[*]" in sample["embedded_json"]["outline"]["__STATE__"]
    probed = call(tool, "scraper_probe", url=f"{BASE}/x", selector="title", selector_type="json",
                  item_selector="results.items[*]", item_selector_type="json", json_blob="__STATE__",
                  more_selectors=["price.amount", "missing"])["data"]["results"]
    assert probed["title"]["values"] == ["Coche 0", "Coche 1", "Coche 2"] and probed["missing"]["matches"] == 0


def test_page_param_pagination_works_on_any_start_url_and_stops_without_new_items(executor):
    def page(number):
        items = "".join(f'<article class="product_pod"><h3><a class="title" href="/item/{n}.html" title="L{n}">x</a></h3>'
                        f'<p class="price_color">£{n}.00</p><p class="star-rating One"></p></article>'
                        for n in range((number - 1) * 2, number * 2))
        return f"<html><body>{items}</body></html>"
    base = f"{BASE}/search/?q=a&min=1"
    pages = {base: page(1), f"{base}&pg=2": page(2), f"{base}&pg=3": page(3), f"{base}&pg=4": page(3)}
    tool = executor(pages)
    recipe = {**LIST_RECIPE, "pagination": {"page_param": "pg"}}
    call(tool, "scraper_save_recipe", recipe=recipe, sample_urls=[base], validation_urls=[f"{base}&pg=2"])
    run = call(tool, "scraper_run", recipe_id="catalogo", start_urls=[base])["data"]
    assert run["rows"] == 8 and run["pages_ok"] == 4 and run["status"] == "completed"
    rows = call(tool, "scraper_dataset_rows", dataset_id=run["dataset_id"], limit=20)["data"]["rows"]
    assert len({row["url"] for row in rows}) == 6
