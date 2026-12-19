"""Real local Chrome/CDP verification; never uses a personal browser or remote site."""
from pathlib import Path
import shutil

import pytest

from scripts.check_browser_resources import check_auto_downloads, check_fixture
from scripts.isolated_browser import isolated_browser


@pytest.fixture
def owned_browser():
    if not shutil.which("agent-browser"):
        pytest.skip("agent-browser is not installed")
    if not (Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome").is_file()
            or any(shutil.which(name) for name in ("google-chrome", "chromium", "chromium-browser"))):
        pytest.skip("Chrome/Chromium is not installed")
    with isolated_browser(timeout=20) as browser:
        yield browser


@pytest.mark.tools
def test_inline_resources_in_owned_browser_with_http_fixture(tmp_path, owned_browser):
    checks = check_fixture(owned_browser, tmp_path / "artifacts")
    assert len(checks) == 11
    assert all(check["ok"] for check in checks)


@pytest.mark.tools
def test_default_download_routes_observed_file_links_without_clicks_or_duplicate_gets(tmp_path, owned_browser):
    checks = check_auto_downloads(owned_browser, tmp_path / "artifacts")
    by_case = {check["case"]: check for check in checks}
    assert set(by_case) == {
        "auto_css_example.csv", "auto_css_inline.png",
        "auto_ref_example.csv", "auto_ref_inline.png",
        "auto_html_rejected_without_fallback", "auto_404_rejected_without_fallback",
    }
    assert all(check["ok"] and check["requests"] == 1 and check["clicks"] == 0
               and check["tabs_unchanged"] for check in checks)
    assert all(check["tool"] == "browser_download" and "strategy" not in check["inputs"]
               for check in checks)
    for case in ("auto_ref_example.csv", "auto_ref_inline.png"):
        assert by_case[case]["inputs"]["selector"].startswith("@e")
