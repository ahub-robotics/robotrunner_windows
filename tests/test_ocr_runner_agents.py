"""The LLM OCR runner must expose every specialist requested by its prompt."""
from pathlib import Path
import os
import subprocess
import sys


def test_runner_registers_system_and_document_without_invoking_models():
    root = Path(__file__).resolve().parents[1]
    program = r'''
from copy import deepcopy
from pathlib import Path
import runpy
import socket
import sys

def forbid_network(*args, **kwargs):
    raise AssertionError("Importing/configuring agents must not connect to a service")
socket.socket.connect = forbid_network
namespace = runpy.run_path(str(Path(sys.argv[1]) / "tests/rpa_challenge_ocr.py"))
config = {"configurable": {
    "models": {"system": {"temperature": 0.2}, "document": {"temperature": 0.1}},
    "system": {"base_dir": "/tmp/ocr-system-test", "groups": ["Data validation"]},
    "document": {"base_dir": "/tmp/ocr-document-test", "limits": {"max_pages": 3}},
}}
original = deepcopy(config)
adapters = namespace["crear_agentes"](config)
assert set(adapters) == {"browser", "excel", "system", "document", "scraper", "desktop", "console", "mail", "database", "cloud", "messaging", "transform"}
registry = namespace["crear_registro"](adapters)
assert {entry["agent_id"] for entry in registry.get_catalog()} == set(adapters)
for role in ("system", "document"):
    assert adapters[role].runnable is namespace[role + "_task"]
    assert adapters[role].configurable[role] == config["configurable"][role]
    assert adapters[role].configurable["models"] == config["configurable"]["models"]
adapters["document"].configurable["document"]["limits"]["max_pages"] = 7
adapters["system"].configurable["models"]["system"]["temperature"] = 0.8
assert config == original
namespace["close_system_runtimes"]()
namespace["close_document_runtimes"]()
namespace["close_scraper_runtimes"]()
namespace["close_desktop_runtimes"]()
namespace["close_console_runtimes"]()
namespace["close_mail_runtimes"]()
namespace["close_database_runtimes"]()
namespace["close_cloud_runtimes"]()
namespace["close_messaging_runtimes"]()
print("runner registry verified")
'''
    environment = dict(os.environ)
    environment.update(RPA_CHROME_AUTOLAUNCH="0", OPENROUTER_API_KEY="test-not-a-real-key")
    result = subprocess.run([sys.executable, "-c", program, str(root)], cwd=root,
                            env=environment, text=True, capture_output=True, timeout=40)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "runner registry verified" in result.stdout
