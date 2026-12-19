import pytest

from toolset.scraper.extract import FormError, form_get_url

PAGE = """<html><body>
<form class="search" action="/teams" method="GET">
  <input type="hidden" name="per_page" value="25">
  <label for="q">Search for Teams</label><input id="q" name="q" placeholder="Team">
  <select name="sort"><option value="name">Name</option><option value="year" selected>Year</option></select>
  <input type="checkbox" name="active" value="1" checked><input type="submit" value="Search">
</form>
<form action="/login" method="post"><input name="username"><input name="password"></form>
</body></html>"""


@pytest.mark.parametrize("key", ["q", "#q", "Search for Teams", "team"])
def test_get_form_becomes_the_url_a_browser_would_load(key):
    result = form_get_url(PAGE, "https://site.test/pages/forms/?x=1", {key: "New York"})
    assert result["url"] == "https://site.test/teams?per_page=25&q=New+York&sort=year&active=1"


def test_post_forms_and_unknown_fields_need_the_browser():
    with pytest.raises(FormError, match="POST"):
        form_get_url(PAGE, "https://site.test/", {"username": "ana"})
    with pytest.raises(FormError, match="coincidan"):
        form_get_url(PAGE, "https://site.test/", {"ciudad": "Madrid"})
