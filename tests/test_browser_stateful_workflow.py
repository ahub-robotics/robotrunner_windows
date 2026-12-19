"""Exercise the START/download/paginate/upload lifecycle in an owned browser."""
from pathlib import Path
import shutil

import pytest

from scripts.check_browser_stateful_workflow import check_external_state_loss, check_stateful_workflow
from scripts.isolated_browser import isolated_browser


@pytest.fixture
def stateful_browser():
    if not shutil.which("agent-browser"):
        pytest.skip("agent-browser is not installed")
    if not (Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome").is_file()
            or any(shutil.which(name) for name in ("google-chrome", "chromium", "chromium-browser"))):
        pytest.skip("Chrome/Chromium is not installed")
    with isolated_browser(timeout=20) as browser:
        yield browser


@pytest.mark.tools
def test_stateful_downloads_and_verified_upload_preserve_the_started_run(tmp_path, stateful_browser):
    checks = check_stateful_workflow(stateful_browser, tmp_path / "artifacts")
    assert all(check["ok"] for check in checks)
    assert {check["case"] for check in checks} == {
        "started_state_protected", "destructive_navigation_blocked",
        "guard_survives_toolset_reconstruction", "resource_download_preserves_started_document",
        "pagination_preserves_state_and_final_ids", "hash_mismatch_prevents_file_selection",
        "verified_upload_submits_exact_bytes_once", "protected_submission_not_repeated",
    }


@pytest.mark.tools
def test_external_reload_invalidates_the_guard_before_file_selection(tmp_path, stateful_browser):
    checks = check_external_state_loss(stateful_browser, tmp_path / "artifacts")
    assert len(checks) == 1
    assert checks[0]["ok"] and checks[0]["submissions"] == 0
