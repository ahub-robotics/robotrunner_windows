"""El perfil de automatización desactiva el aviso de contraseñas filtradas.

Ese aviso es un diálogo modal de Chrome que, tras enviar un login, descarta
toda entrada a la pestaña mientras la CLI sigue respondiendo "ok".
"""
import json

from toolset.browser import chrome_launcher as cl


def _prefs(profile):
    return json.loads((profile / "Default" / "Preferences").read_text(encoding="utf-8"))


def test_new_profile_gets_prefs(tmp_path):
    assert not cl.profile_hardened(tmp_path)
    cl.prepare_profile(tmp_path)
    prefs = _prefs(tmp_path)
    assert prefs["profile"]["password_manager_leak_detection"] is False
    assert prefs["profile"]["password_manager_enabled"] is False
    assert prefs["credentials_enable_service"] is False
    assert cl.profile_hardened(tmp_path)


def test_existing_prefs_are_kept(tmp_path):
    path = tmp_path / "Default" / "Preferences"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"profile": {"name": "RPA", "password_manager_leak_detection": True},
                                "download": {"default_directory": "/x"}}), encoding="utf-8")
    cl.prepare_profile(tmp_path)
    prefs = _prefs(tmp_path)
    assert prefs["profile"]["name"] == "RPA"
    assert prefs["download"] == {"default_directory": "/x"}
    assert prefs["profile"]["password_manager_leak_detection"] is False


def test_launch_prepares_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("RPA_CHROME_PROFILE", str(tmp_path))
    monkeypatch.setenv("RPA_CHROME_PATH", "/bin/true")
    launched = []
    monkeypatch.setattr(cl.subprocess, "Popen", lambda command, **kw: launched.append(command))
    cl._launch(9999)
    assert launched and cl.profile_hardened(tmp_path)
