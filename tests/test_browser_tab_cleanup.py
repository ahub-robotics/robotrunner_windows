"""Al terminar una ejecución se cierran solo las pestañas que abrió. Sin navegador."""
import os
import tempfile

import pytest

from toolset.browser.tab_cleanup import RunTabTracker, cdp_http_base


class Fake(RunTabTracker):
    def __init__(self, before, after, fail=(), registry=None):
        super().__init__(cdp="9223", registry=registry or tempfile.mkdtemp())
        self.before, self.after, self.fail, self.closed = before, after, set(fail), []
        self._calls = 0

    def _pages(self):
        self._calls += 1
        return [{"id": i, "type": "page"} for i in (self.before if self._calls == 1 else self.after)]

    def _close(self, target_id):
        if target_id in self.fail:
            raise OSError("boom")
        self.closed.append(target_id)


def test_only_tabs_opened_during_run_are_closed():
    t = Fake(["user"], ["new2", "user", "new1"]).start()
    assert t.close() == {"closed": ["new2", "new1"], "kept": [], "errors": []}


def test_keeps_one_page_when_all_belong_to_run():
    t = Fake([], ["recent", "older"]).start()
    report = t.close()
    assert report["kept"] == ["recent"] and report["closed"] == ["older"]


def test_nothing_new_nothing_closed():
    t = Fake(["a", "b"], ["a", "b"]).start()
    assert t.close() == {"closed": [], "kept": [], "errors": []}


def test_errors_are_reported_not_raised():
    t = Fake(["user"], ["x", "user"], fail={"x"}).start()
    report = t.close()
    assert report["closed"] == [] and report["errors"]


def test_unreachable_browser_at_start_counts_everything_as_run():
    class Down(Fake):
        def _pages(self):
            self._calls += 1
            if self._calls == 1:
                raise OSError("not running")
            return [{"id": i, "type": "page"} for i in self.after]
    t = Down([], ["p1", "p2"]).start()
    assert t.close()["closed"] == ["p2"]


def test_without_start_nothing_is_closed():
    assert Fake(["a"], ["a", "b"]).close()["closed"] == []


@pytest.mark.parametrize("value,expected", [
    ("9223", "http://127.0.0.1:9223"),
    ("http://localhost:9222", "http://localhost:9222"),
    ("ws://127.0.0.1:9222/devtools/browser/abc", "http://127.0.0.1:9222"),
    ("", None), ("nonsense", None),
])
def test_cdp_http_base(value, expected):
    assert cdp_http_base(value) == expected


def test_concurrent_live_run_defers_and_last_run_cleans_up(tmp_path):
    first = Fake(["user"], ["user", "mine", "theirs"], registry=tmp_path).start()
    (tmp_path / f"{os.getppid()}-other.json").write_text("{}")  # otra ejecución viva
    report = first.close()
    assert report["closed"] == [] and set(report["deferred"]) == {"mine", "theirs"}
    (tmp_path / f"{os.getppid()}-other.json").unlink()
    last = Fake(["user", "mine", "theirs"], ["user", "mine", "theirs", "last"], registry=tmp_path).start()
    assert sorted(last.close()["closed"]) == ["last", "mine", "theirs"]


def test_dead_run_markers_do_not_block_cleanup(tmp_path):
    (tmp_path / "999999-dead.json").write_text("{}")
    t = Fake(["user"], ["user", "new"], registry=tmp_path).start()
    assert t.close()["closed"] == ["new"]
